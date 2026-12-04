"""Outbound order confirmation rehearsal; adapters are in-process, never MQTT clients."""

from uuid import uuid4

TIMEOUT_MS = 1000
ADAPTERS = ('lynx', 'kite')
OUTCOMES = ('accept', 'reject', 'silent', 'mismatch')


def make_order(order_id, adapter):
    return {
        'orderId': order_id, 'orderUpdateId': 0, 'manufacturer': adapter,
        'serialNumber': f'sim-{adapter}',
        'nodes': [{'nodeId': key, 'sequenceId': seq, 'released': True, 'actions': []}
                  for key, seq in [('A', 0), ('C', 2)]],
        'edges': [{'edgeId': 'AC', 'sequenceId': 1, 'released': True,
                   'startNodeId': 'A', 'endNodeId': 'C', 'actions': []}],
    }


def lynx(order, case):
    """One adapter acknowledges with state or returns an order validation error."""
    if case == 'silent':
        return []
    state = {key: order[key] for key in ('orderId', 'orderUpdateId', 'manufacturer', 'serialNumber')}
    if case == 'mismatch':
        state['orderUpdateId'] += 1
    if case == 'reject':
        state['errors'] = [{'errorType': 'validationError', 'errorReferences': [
            {'referenceKey': 'orderId', 'referenceValue': order['orderId']},
            {'referenceKey': 'orderUpdateId', 'referenceValue': str(order['orderUpdateId'])}]}]
        state.pop('orderId')
    return [(100, state)]


def kite(order, case):
    """Another adapter emits its previous order first, then a later state."""
    old = {'orderId': 'previous-order', 'orderUpdateId': 0, 'manufacturer': 'kite', 'serialNumber': 'sim-kite'}
    if case == 'silent':
        return [(50, old)]
    if case == 'mismatch':
        return [(50, old), (350, {**old, 'orderId': order['orderId'], 'serialNumber': 'sim-other'})]
    return [(50, old), (350, lynx(order, case)[0][1])]


def confirmation(order, state):
    if any(state.get(key) != order[key] for key in ('manufacturer', 'serialNumber')):
        return None
    for error in state.get('errors', []):
        refs = {ref['referenceKey']: ref['referenceValue'] for ref in error.get('errorReferences', [])}
        if (error.get('errorType') in {'orderError', 'validationError'} and refs.get('orderId') == order['orderId']
                and refs.get('orderUpdateId') == str(order['orderUpdateId'])):
            return 'rejected'
    if state.get('orderId') == order['orderId'] and state.get('orderUpdateId') == order['orderUpdateId']:
        return 'accepted'
    return None


def rehearse(adapter, case):
    order = make_order(f'lab-{uuid4().hex}', adapter)
    events = [{'status': 'sent', 'elapsed_ms': 0}]
    for delay, state in {'lynx': lynx, 'kite': kite}[adapter](order, case):
        if delay >= TIMEOUT_MS:
            break
        result = confirmation(order, state)
        events.append({'status': result or 'ignored_state', 'elapsed_ms': delay})
        if result:
            break
    if events[-1]['status'] not in {'accepted', 'rejected'}:
        events.append({'status': 'timed_out', 'elapsed_ms': TIMEOUT_MS})
    return {'mode': 'simulated', 'adapter': adapter, 'case': case, 'order': order,
            'status': events[-1]['status'], 'events': events}
