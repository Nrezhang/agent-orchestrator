import unittest
from agent_orchestrator.graph import agent_tree


def chat(id_, parent=None, role='worker', status='idle', project='p'):
    return dict(id=id_, parent=parent, role=role, status=status, project=project, project_name=project)


class AgentGraph(unittest.TestCase):
    def test_parent_before_children_and_active_siblings_first(self):
        data = [chat('review', 'done', 'reviewer'), chat('done', 'lead'),
                chat('active', 'lead', status='running'), chat('lead', role='lead')]
        tree = agent_tree(data)
        self.assertEqual([c['id'] for c in tree], ['lead', 'active', 'done', 'review'])
        self.assertEqual([c['graph_depth'] for c in tree], [0, 1, 1, 2])
        self.assertEqual(tree[-1]['graph_parent'], 'done')
        self.assertNotIn('graph_depth', data[0])

    def test_cycles_orphans_and_cross_project_edges_do_not_lose_agents(self):
        data = [chat('a', 'b'), chat('b', 'a'), chat('self', 'self'),
                chat('orphan', 'missing'), chat('other', 'a', project='q')]
        tree = agent_tree(data)
        self.assertEqual(len(tree), len(data))
        self.assertEqual({c['id'] for c in tree}, {c['id'] for c in data})
        self.assertIsNone(next(c for c in tree if c['id'] == 'other')['graph_parent'])
        positions = {c['id']: i for i, c in enumerate(tree)}
        for c in tree:
            if c['graph_parent']:
                self.assertLess(positions[c['graph_parent']], positions[c['id']])

    def test_deep_graph_is_iterative(self):
        tree = agent_tree([chat(str(i), str(i-1) if i else None) for i in range(1100)])
        self.assertEqual(tree[-1]['graph_depth'], 1099)
