"""Bounded Blueprint graph evidence for planning, retaining executable identities."""


def compact_graph(data, max_nodes=64, max_links=256):
    """Project a native graph inspection without sampling away its pin names.

    The enclosing observation retains freshness and provenance. Omission counts
    describe this projection only and never establish absence in the real graph.
    """
    if isinstance(data, dict) and data.get('graph_projection') is True:
        return data
    if not (isinstance(data, dict) and isinstance(data.get('nodes'), list)
            and isinstance(data.get('pins'), list) and isinstance(data.get('connections'), list)):
        return None
    nodes = [node for node in data['nodes'] if isinstance(node, dict) and node.get('guid')]
    # Newly created nodes normally appear at the end of the editor's array.
    selected = nodes[-max_nodes:] if max_nodes else []
    identities = {node['guid'] for node in selected}
    by_node = {guid: [] for guid in identities}
    omitted_pins = 0
    for pin in data['pins']:
        if not isinstance(pin, dict):
            continue
        guid = pin.get('node_guid')
        if guid not in identities or len(by_node[guid]) >= 48:
            omitted_pins += 1
            continue
        row = {key: pin[key] for key in ('name', 'direction', 'category', 'subcategory', 'default_value') if key in pin}
        if isinstance(row.get('default_value'), str) and len(row['default_value']) > 256:
            row['default_value'] = {'omitted': True, 'length': len(row['default_value'])}
        by_node[guid].append(row)
    result = {key: data[key] for key in ('blueprint', 'graph', 'compile_status') if key in data}
    result['graph_projection'] = True
    result['nodes'] = []
    for node in selected:
        row = {key: node[key] for key in ('guid', 'title', 'class', 'function_name', 'owner_class', 'input_action') if key in node}
        row['pins'] = by_node[node['guid']]
        result['nodes'].append(row)
    # Node metadata is already indexed by GUID above.
    result['connections'] = [
        {side: {key: value for key, value in edge[side].items() if key in ('guid', 'pin')}
         for side in ('from', 'to')}
        for edge in data['connections']
        if isinstance(edge, dict) and all(isinstance(edge.get(k), dict) and edge[k].get('guid') in identities
                                          for k in ('from', 'to'))
    ][:max_links]
    result['omitted'] = {'nodes': len(nodes) - len(selected), 'pins': omitted_pins,
                         'connections': len(data['connections']) - len(result['connections'])}
    result['notice'] = ('Graph observation. Reuse inspected GUIDs and exact pin names when extending existing nodes. '
                        'Repeated titles identify distinct nodes. Omitted entries require focused inspection or archive recall. '
                        'Check observation freshness before wiring. Existing similar nodes do not forbid intentional new nodes.')
    return result
