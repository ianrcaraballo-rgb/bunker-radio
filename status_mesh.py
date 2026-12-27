"""Meshtastic for the status board, run by status.py with venv-status's Python (it needs the
meshtastic package; Bluetooth also uses bleak, MQTT paho-mqtt and cryptography):

    venv-status/bin/python status_mesh.py usb|ble|mqtt '<settings json>' <output file>

Connects one way, keeps a summary up to date, and rewrites the output file every few seconds:
  {"online", "active_nodes", "window_min", "total_nodes", "node_name", "battery_pct", "transport",
   "channels": [names], "messages": [{"sender", "text", "received", "channel", "private"}],
   "nodes": [{"id", "name", "short", "lat", "lon", "heard", "me"}], "written", "error"}
Messages from every channel are kept (newest first, MAX_MESSAGES of them), with the channel's name
("channel") and whether it was sent to this node alone ("private"); the board filters them. The
node's channels are read again every CHANNEL_EVERY seconds, so one added from the phone app shows up.
Every message is also appended to the log (settings "log", one JSON object per line), which the
board searches and which brings the last ones back after a restart or a reboot. "nodes" are the
nodes that sent a position, heard within NODE_MAX_AGE, for the radar scope.

usb   a node plugged into this machine ("port": "" finds it)
ble   a node by Bluetooth address
mqtt  a broker (default the public mqtt.meshtastic.org): decodes encrypted packets with the channel
      key (default "AQ==", the LongFast key), counts nodes heard, and keeps text messages. With
      "radius_nm", only nodes known to be within that distance of home are counted.
"""

import base64
import json
import math
import os
import signal
import sys
import threading
import time
from datetime import datetime

TRANSPORT, CONF, OUT = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
WINDOW = int(CONF.get("window_min", 15)) * 60
state = {"online": False, "active_nodes": None, "window_min": WINDOW // 60, "total_nodes": None, "node_name": "",
         "battery_pct": None, "transport": TRANSPORT.upper(), "channels": [], "messages": [], "nodes": [],
         "error": "connecting..."}
MAX_MESSAGES = 40
CHANNEL_EVERY = 60
NODE_MAX_AGE = 24 * 3600
LOG = CONF.get("log") or ""


def read_log_tail():
    """The last messages this transport logged, newest first (the log's tail is enough)."""
    out = []
    try:
        with open(LOG, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 256 * 1024))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return out
    for line in reversed(lines):
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("transport") == state["transport"]:
            out.append({k: m.get(k) for k in ("sender", "text", "private", "channel", "received", "id")})
            if len(out) >= MAX_MESSAGES:
                break
    return out


state["messages"] = read_log_tail()
seen_ids = {m["id"] for m in state["messages"] if m.get("id")}
lock = threading.Lock()
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())


def write():
    with lock:
        doc = dict(state, written=time.time())
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f)
    os.replace(tmp, OUT)


def add_message(sender, text, private, channel=None, packet_id=None, sender_id=None):
    """channel: the channel's name ("LongFast", "Family"...). packet_id drops the copies of one
    message that MQTT gateways (or a reconnect) hand over again."""
    if packet_id:
        if packet_id in seen_ids:
            return
        seen_ids.add(packet_id)
    m = {"sender": sender, "text": text, "private": private,
         "channel": str(channel) if channel not in (None, "") else "",
         "received": datetime.now().astimezone().isoformat(timespec="seconds"), "id": packet_id}
    with lock:
        state["messages"].insert(0, m)
        del state["messages"][MAX_MESSAGES:]
        if m["channel"] and m["channel"] not in state["channels"]:
            state["channels"].append(m["channel"])
    if LOG:
        try:
            os.makedirs(os.path.dirname(LOG), exist_ok=True)
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(dict(m, transport=state["transport"], sender_id=sender_id, ts=round(time.time())),
                                   ensure_ascii=False) + "\n")
        except OSError:
            pass
    write()


# ---------------------------------------------------------------- USB / Bluetooth: the node's own API

def find_node_port():
    """Meshtastic's own port search, minus plain FTDI adapters (nodes rarely use them; other gear on
    this machine does). Name the port in status.json to use one anyway."""
    import glob
    import meshtastic.util
    ftdi = {os.path.realpath(p) for p in glob.glob("/dev/serial/by-id/*FTDI*")}
    if CONF.get("avoid"):               # the MeshCore node's
        ftdi.add(os.path.realpath(CONF["avoid"]))
    ports = [p for p in meshtastic.util.findPorts(True) if os.path.realpath(p) not in ftdi]
    return ports[0] if ports else None


PRESET_NAMES = {"LONG_FAST": "LongFast", "LONG_SLOW": "LongSlow", "LONG_MODERATE": "LongModerate",
                "VERY_LONG_SLOW": "VeryLongSlow", "MEDIUM_FAST": "MediumFast", "MEDIUM_SLOW": "MediumSlow",
                "SHORT_FAST": "ShortFast", "SHORT_SLOW": "ShortSlow", "SHORT_TURBO": "ShortTurbo"}


def node_channels(iface):
    """{index: name} of the node's enabled channels. The primary channel with no name of its own is
    called by its modem preset, as the Meshtastic apps show it (LongFast)."""
    out = {}
    try:
        from meshtastic.protobuf import config_pb2
        preset = config_pb2.Config.LoRaConfig.ModemPreset.Name(iface.localNode.localConfig.lora.modem_preset)
    except Exception:
        preset = "LONG_FAST"
    try:
        for ch in iface.localNode.channels or []:
            if ch.role == 0:            # disabled
                continue
            out[ch.index] = ch.settings.name or (PRESET_NAMES.get(preset, preset.title()) if ch.role == 1
                                                 else f"Channel {ch.index}")
    except Exception:
        pass
    return out


def run_node():
    from pubsub import pub
    import meshtastic.serial_interface
    lost = threading.Event()
    chans = {}

    def on_text(packet, interface):
        d = packet.get("decoded") or {}
        me = interface.myInfo.my_node_num if interface.myInfo else None
        frm = packet.get("from")
        node = (interface.nodesByNum or {}).get(frm) or {}
        name = (node.get("user") or {}).get("longName") or packet.get("fromId") or str(frm)
        idx = packet.get("channel", 0)
        add_message(name, d.get("text", ""), packet.get("to") == me, chans.get(idx) or f"Channel {idx}",
                    packet.get("id"), packet.get("fromId"))

    pub.subscribe(on_text, "meshtastic.receive.text")
    pub.subscribe(lambda interface=None, **_: lost.set(), "meshtastic.connection.lost")
    while not stop.is_set():
        lost.clear()
        iface = None
        try:
            if TRANSPORT == "ble":
                import meshtastic.ble_interface
                iface = meshtastic.ble_interface.BLEInterface(CONF.get("address") or None)
            else:
                port = CONF.get("port") or find_node_port()
                if not port:
                    raise RuntimeError("no node plugged in")
                iface = meshtastic.serial_interface.SerialInterface(devPath=port)
            with lock:
                state["error"] = None
            read_at = 0
            while not stop.is_set() and not lost.is_set():
                # a node pulled out of the USB port doesn't always say so: watch the port itself
                if TRANSPORT == "usb" and not os.path.exists(port):
                    raise RuntimeError("node unplugged")
                now = time.time()
                if now - read_at >= CHANNEL_EVERY:      # the node's channels, again: one may have been added
                    read_at = now
                    found = node_channels(iface)
                    if found:
                        chans.clear()
                        chans.update(found)
                    with lock:
                        state["channels"] = list(chans.values()) + [c for c in state["channels"] if c not in chans.values()]
                me = iface.getMyNodeInfo() or {}
                nodes = list((iface.nodes or {}).values())
                placed = []
                for n in nodes:
                    pos, user = n.get("position") or {}, n.get("user") or {}
                    lat, lon = pos.get("latitude"), pos.get("longitude")
                    if lat is None and pos.get("latitudeI"):
                        lat, lon = pos["latitudeI"] * 1e-7, pos.get("longitudeI", 0) * 1e-7
                    mine = n.get("num") == me.get("num")
                    heard = n.get("lastHeard") or (now if mine else 0)
                    if lat and lon and now - heard <= NODE_MAX_AGE:
                        placed.append({"id": user.get("id") or f"!{n.get('num', 0):08x}", "name": user.get("longName") or "",
                                       "short": user.get("shortName") or "", "lat": round(lat, 5), "lon": round(lon, 5),
                                       "heard": heard, "me": mine})
                with lock:
                    state.update(online=True, total_nodes=len(nodes), nodes=placed,
                                 active_nodes=sum(1 for n in nodes if n.get("num") != me.get("num")
                                                  and now - (n.get("lastHeard") or 0) <= WINDOW),
                                 node_name=(me.get("user") or {}).get("longName") or "",
                                 battery_pct=(me.get("deviceMetrics") or {}).get("batteryLevel"))
                write()
                stop.wait(3)
        except Exception as e:
            msg = str(e) or type(e).__name__
            if TRANSPORT == "usb" and ("No Meshtastic device" in msg or "could not open" in msg.lower()):
                msg = "no node plugged in"
            with lock:
                state.update(online=False, error=msg[:70])
            write()
        finally:
            try:
                iface and iface.close()
            except Exception:
                pass
        stop.wait(10)


# ---------------------------------------------------------------- MQTT

def mqtt_topic():
    """The topic set outright, or msh/<region>/<area>/# from the board's settings."""
    if CONF.get("topic"):
        return CONF["topic"]
    region = CONF.get("region") or "US"
    area = CONF.get("area") or ""
    return f"msh/{region}/{area + '/' if area else ''}#"


TOPIC = mqtt_topic()


def run_mqtt():
    import paho.mqtt.client as mqtt
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from meshtastic.protobuf import mesh_pb2, mqtt_pb2, portnums_pb2

    key = base64.b64decode(CONF.get("key") or "AQ==")
    if len(key) == 1:          # "AQ==" and friends: the well-known default key, varied by its last byte
        key = base64.b64decode("1PG7OiApB1nwvP+rz05pAQ==")[:-1] + bytes([key[0]])
    home = CONF.get("home")
    radius = CONF.get("radius_nm")
    heard, names, where = {}, {}, {}

    def nm(a, b):
        p1, p2 = math.radians(a[0]), math.radians(b[0])
        h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
        return 2 * math.asin(min(1, math.sqrt(h))) * 3440.065

    def decode(p):
        if p.HasField("decoded"):
            return p.decoded
        nonce = p.id.to_bytes(8, "little") + getattr(p, "from").to_bytes(8, "little")
        dec = Cipher(algorithms.AES(key), modes.CTR(nonce)).decryptor()
        data = mesh_pb2.Data()
        data.ParseFromString(dec.update(p.encrypted) + dec.finalize())
        return data

    def on_message(client, userdata, msg):
        if "/json/" in msg.topic or "/stat/" in msg.topic or "/map/" in msg.topic:
            return
        try:
            env = mqtt_pb2.ServiceEnvelope.FromString(msg.payload)
            p = env.packet
            d = decode(p)
        except Exception:
            return            # another channel's key, or not a Meshtastic packet
        frm = getattr(p, "from")
        try:
            if d.portnum == portnums_pb2.NODEINFO_APP:
                u = mesh_pb2.User.FromString(d.payload)
                names[frm] = u.long_name or u.short_name
            elif d.portnum == portnums_pb2.POSITION_APP:
                pos = mesh_pb2.Position.FromString(d.payload)
                if pos.latitude_i:
                    where[frm] = (pos.latitude_i * 1e-7, pos.longitude_i * 1e-7)
            elif d.portnum == portnums_pb2.TEXT_MESSAGE_APP:
                if not radius or not home or (frm in where and nm(home, where[frm]) <= radius):
                    add_message(names.get(frm) or f"!{frm:08x}", d.payload.decode("utf-8", "replace"), False,
                                env.channel_id or None, p.id or None, f"!{frm:08x}")
        except Exception:
            return
        heard[frm] = time.time()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bunker-console-{os.getpid()}")
    if CONF.get("user"):
        client.username_pw_set(CONF["user"], CONF.get("password") or "")

    def on_connect(c, userdata, flags, reason, props=None):
        if reason == 0:
            c.subscribe(TOPIC)
            with lock:
                state.update(online=True, error=None)
        else:
            with lock:
                state.update(online=False, error=f"broker refused: {reason}")

    def on_disconnect(c, userdata, flags, reason, props=None):
        with lock:
            state.update(online=False, error="broker disconnected" if not stop.is_set() else None)

    client.on_connect, client.on_message, client.on_disconnect = on_connect, on_message, on_disconnect
    client.reconnect_delay_set(5, 60)
    try:
        client.connect_async(CONF.get("host") or "mqtt.meshtastic.org", int(CONF.get("port") or 1883), 60)
    except Exception as e:
        with lock:
            state["error"] = str(e)[:70]
    client.loop_start()
    with lock:
        state["node_name"] = f"{CONF.get('host')} {TOPIC}"
    while not stop.is_set():
        now = time.time()
        recent = [n for n, t in heard.items() if now - t <= WINDOW]
        if radius and home:
            recent = [n for n in recent if n in where and nm(home, where[n]) <= radius]
        placed = [{"id": f"!{n:08x}", "name": names.get(n, ""), "short": "", "lat": round(where[n][0], 5),
                   "lon": round(where[n][1], 5), "heard": heard[n], "me": False}
                  for n in list(where) if n in heard and now - heard[n] <= NODE_MAX_AGE]
        with lock:
            state.update(active_nodes=len(recent), total_nodes=len(heard), nodes=placed)
        write()
        stop.wait(3)
    client.loop_stop()
    client.disconnect()


if __name__ == "__main__":
    write()
    try:
        run_mqtt() if TRANSPORT == "mqtt" else run_node()
    except ImportError as e:
        with lock:
            state["error"] = f"missing package: {e.name}"
        write()
        stop.wait(3600)
    try:
        os.remove(OUT)
    except OSError:
        pass
