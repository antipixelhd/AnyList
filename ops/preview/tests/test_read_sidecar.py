import unittest
from pathlib import Path


DIRECTORY = Path(__file__).parents[1]


class ReadSidecarTemplateTests(unittest.TestCase):
    def test_default_environment_and_slot_port_are_present(self):
        environment = (DIRECTORY / 'environment.example').read_text()
        slots = (DIRECTORY / 'slots.json').read_text()
        self.assertIn('RUST_READ_SIDECAR=0', environment)
        self.assertIn('RUST_READ_PORT=8201', environment)
        self.assertIn('RUST_READ_RAM_BUDGET_MB=64', environment)
        self.assertIn('"read_port": 8201', slots)

    def test_service_contains_required_runtime_environment_and_gating(self):
        template = (DIRECTORY / 'read-sidecar.service.in').read_text()
        for token in (
            'ExecStart=/srv/anylist-preview/@BRANCH@/bin/anylist-read-sidecar',
            'EnvironmentFile=/etc/anylist-preview/@BRANCH@.env',
            'Environment=RUST_READ_HOST=127.0.0.1',
            'Environment=RUST_READ_PORT=@READ_PORT@',
            'Environment=RUST_READ_RAM_BUDGET_MB=@READ_RAM_BUDGET_MB@',
            'DATABASE_URL', 'SECRET_KEY', 'PREVIEW_SLOT',
            'UPSTREAM_FRONTEND_URL', 'UPSTREAM_BACKEND_URL',
            'ExecCondition=/bin/sh -c',
        ):
            self.assertIn(token, template)

    def test_public_socket_has_explicit_burst_capacity(self):
        socket = (DIRECTORY / 'public-beta.socket').read_text()
        service = (DIRECTORY / 'public-beta.service').read_text()
        self.assertIn('Backlog=4096', socket)
        self.assertIn('MaxConnections=4096', socket)
        self.assertIn('LimitNOFILE=8192', service)


if __name__ == '__main__':
    unittest.main()
