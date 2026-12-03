"""Loopback-only VDA 5050 2.1 lab profile; not a hardware driver."""

import argparse
from datetime import datetime, timezone
import json
import re
import time
from urllib.request import build_opener, ProxyHandler, Request

VERSION = '2.1.0'
TOPIC_ROOT = 'motiva-sim/v2'
IDENTITY = re.compile(r'[A-Za-z0-9._-]{1,48}\Z')


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def envelope(robot, header_id, **fields):
    return dict(fields, version=VERSION, manufacturer='MotivaSim', serialNumber=robot,
                headerId=header_id, timestamp=timestamp())


def valid(robot, body):
    if (not isinstance(body, dict) or body.get('version') != VERSION or body.get('manufacturer') != 'MotivaSim'
            or body.get('serialNumber') != robot or type(body.get('headerId')) is not int
            or not 0 <= body['headerId'] < 2**32):
        return False
    try:
        stamp = body['timestamp']
        if not isinstance(stamp, str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z', stamp):
            return False
        return abs(time.time() - datetime.fromisoformat(stamp).timestamp()) <= 30
    except (ValueError, KeyError):
        return False


def order_fields(order_id, path):
    return {
        'orderId': order_id, 'orderUpdateId': 0,
        'nodes': [{'nodeId': n, 'sequenceId': 2 * i, 'released': True, 'actions': []} for i, n in enumerate(path)],
        'edges': [{'edgeId': f'{a}->{b}', 'sequenceId': 2 * i + 1, 'released': True,
                   'startNodeId': a, 'endNodeId': b, 'actions': []} for i, (a, b) in enumerate(zip(path, path[1:]))],
    }


class Bridge:
    def __init__(self, client, robot, request):
        self.client, self.robot, self.request = client, robot, request
        self.topic = f'{TOPIC_ROOT}/MotivaSim/{robot}'
        self.header = 0

    def connected(self):
        for stream in ('state', 'connection'):
            self.client.subscribe(f'{self.topic}/{stream}', qos=1)

    def receive(self, topic, raw, retained=False):
        stream = topic.rsplit('/', 1)[-1]
        if retained or stream not in ('state', 'connection') or topic != f'{self.topic}/{stream}' or len(raw) > 16000:
            return
        payload = json.loads(raw)
        if valid(self.robot, payload):
            self.request('message', {'robot': self.robot, 'stream': stream, 'message': payload})

    def poll(self):
        order = self.request('poll', {'robot': self.robot}).get('order')
        if order:
            self.header = (self.header + 1) % 2**32
            payload = envelope(self.robot, self.header, **order)
            self.client.publish(f'{self.topic}/order', json.dumps(payload), qos=1, retain=False)


class Simulator:
    """One in-memory robot; a duplicate initial order does not repeat the move."""
    def __init__(self, robot):
        self.robot = robot
        self.header = 0
        self.seen = set()
        self.order = None
        self.step = 0

    def receive_order(self, payload):
        if not valid(self.robot, payload) or payload.get('orderUpdateId') != 0:
            return
        order_id, nodes = payload.get('orderId'), payload.get('nodes')
        if not isinstance(order_id, str) or not isinstance(nodes, list) or not nodes or order_id in self.seen:
            return
        if self.order and self.step < 3:
            return
        self.order = payload
        self.seen.add(order_id)
        self.step = 0

    def state(self):
        self.header = (self.header + 1) % 2**32
        now_moving = self.order is not None and self.step < 2
        if now_moving:
            self.step += 1
        elif self.order:
            self.step = 3
        nodes = self.order['nodes'] if self.order else []
        last_node = (nodes[0] if now_moving else nodes[-1]) if nodes else {}
        return envelope(self.robot, self.header, orderId=self.order['orderId'] if self.order else '', orderUpdateId=0,
                        driving=now_moving, paused=False, operatingMode='AUTOMATIC', errors=[], actionStates=[],
                        nodeStates=nodes[1:] if now_moving else [], edgeStates=self.order['edges'] if now_moving else [],
                        lastNodeId=last_node.get('nodeId', ''), lastNodeSequenceId=last_node.get('sequenceId', 0),
                        agvPosition={'x': 10, 'y': 10, 'positionInitialized': True},
                        batteryState={'batteryCharge': 90, 'charging': False},
                        safetyState={'eStop': 'NONE', 'fieldViolation': False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('bridge', 'robot'))
    parser.add_argument('robot')
    parser.add_argument('--broker-port', type=int, default=1883)
    parser.add_argument('--api-port', type=int, default=8787)
    args = parser.parse_args()
    if not IDENTITY.fullmatch(args.robot):
        parser.error('Invalid robot identifier')
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        parser.error('Install the optional MQTT dependency from requirements-simulator.txt')
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f'motiva-sim-{args.mode}-{args.robot}')
    opener = build_opener(ProxyHandler({}))

    def request(action, payload):
        with opener.open(Request(f'http://127.0.0.1:{args.api_port}/api/simulator/vda/{action}',
                                 data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'}), timeout=2) as response:
            return json.load(response)

    bridge = Bridge(client, args.robot, request)
    robot = Simulator(args.robot)

    def connected(client, userdata, flags, reason, properties):
        if reason == 0:
            if args.mode == 'bridge':
                bridge.connected()
            else:
                client.subscribe(f'{bridge.topic}/order', qos=1)

    def receive(client, userdata, message):
        try:
            if args.mode == 'bridge':
                bridge.receive(message.topic, message.payload, message.retain)
            elif not message.retain and len(message.payload) <= 16000:
                robot.receive_order(json.loads(message.payload))
        except (ValueError, UnicodeError, OSError):
            pass  # The next periodic state/order retries after an API outage.

    client.on_connect, client.on_message = connected, receive
    client.connect_async('127.0.0.1', args.broker_port, 10)
    client.loop_start()
    try:
        while True:
            if client.is_connected():
                try:
                    if args.mode == 'bridge':
                        bridge.poll()
                    else:
                        client.publish(f'{bridge.topic}/state', json.dumps(robot.state()), qos=1, retain=False)
                except OSError:
                    pass  # Durable API order remains pending until robot state acknowledges it.
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        client.disconnect()
        client.loop_stop()


if __name__ == '__main__':
    main()
