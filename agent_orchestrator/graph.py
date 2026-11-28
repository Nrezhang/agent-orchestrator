"""Cycle-safe presentation of recorded agent relationships, shared by both UIs."""


def agent_tree(chats):
    by_id = {chat['id']: chat for chat in chats}
    parents = {}
    for chat in chats:
        parent = by_id.get(chat.get('parent'))
        parents[chat['id']] = parent['id'] if parent and parent['project'] == chat['project'] and parent is not chat else None
    for id_ in parents:
        seen, cursor = {id_}, parents[id_]
        while cursor is not None:
            if cursor in seen:
                parents[id_] = None
                break
            seen.add(cursor)
            cursor = parents[cursor]
    children = {}
    for id_, parent in parents.items():
        children.setdefault(parent, []).append(id_)
    for ids in children.values():
        ids.sort(key=lambda id_: (by_id[id_]['project_name'], by_id[id_]['role'] != 'lead', by_id[id_]['status'] != 'running'))
    result, pending = [], [(id_, 0) for id_ in reversed(children.get(None, []))]
    while pending:
        id_, depth = pending.pop()
        result.append(dict(by_id[id_], graph_parent=parents[id_], graph_depth=depth))
        pending.extend((child, depth + 1) for child in reversed(children.get(id_, [])))
    return result
