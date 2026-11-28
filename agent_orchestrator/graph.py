"""Cycle-safe presentation of recorded agent relationships, shared by both UIs."""


def active_tree(db, chats):
    """Only retire stopped work whose owning PR has a confirmed terminal state."""
    retired = {row[0] for row in db.execute("""
        SELECT c.id FROM chats c
        JOIN tasks t ON t.project=c.project AND t.chat=CASE c.role
            WHEN 'reviewer' THEN c.parent ELSE c.id END
        LEFT JOIN features f ON f.project=t.project AND (f.id=t.feature OR f.integration_task=t.id)
        JOIN pull_requests pr ON pr.url=pr_url(CASE WHEN f.id IS NULL THEN t.pr ELSE f.pr END)
        WHERE c.role IN ('worker','reviewer') AND c.status IN ('finished','idle','failed','interrupted')
          AND t.status IN ('needs_review','verified','blocked') AND pr.state IN ('MERGED','CLOSED')
          AND NOT (c.role='worker' AND f.integration_task IS t.id AND f.status IN ('integrating','publishing','drafting'))
          AND NOT EXISTS (SELECT 1 FROM active_checks k WHERE k.chat=c.id)
          AND NOT EXISTS (SELECT 1 FROM lead_questions q WHERE q.worker=c.id AND q.status!='answered')
          AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.chat=c.id AND r.status='running')
    """)}
    return agent_tree([chat for chat in chats if chat['id'] not in retired])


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
