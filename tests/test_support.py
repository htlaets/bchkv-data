"""Exercise the authenticated HTTP API with distinct real accounts, not forged roles."""

from fastapi.testclient import TestClient

PASSWORDS = {
    'admin': 'Admin_Strong_Password_1234',
    'steward': 'Steward_Strong_Password_1234',
    'viewer': 'Viewer_Strong_Password_1234',
}


class AuthenticatedTestClient:
    def __init__(self, inner: TestClient):
        self.inner = inner
        r = inner.post(
            '/api/auth/setup', json={'username': 'admin', 'password': PASSWORDS['admin']}
        )
        assert r.status_code == 201, r.text
        csrf = r.json()['csrf_token']
        for role in ('steward', 'viewer'):
            r = inner.post(
                '/api/auth/users',
                json={'username': role, 'password': PASSWORDS[role], 'role': role},
                headers={'X-CSRF-Token': csrf},
            )
            assert r.status_code == 201, r.text
        self.active = 'admin'
        self.csrf = csrf
        self._login('viewer')

    def _login(self, role):
        if self.active == role:
            return
        r = self.inner.post('/api/auth/login', json={'username': role, 'password': PASSWORDS[role]})
        assert r.status_code == 200, r.text
        self.active = role
        self.csrf = r.json()['csrf_token']

    def _request(self, method, path, **kwargs):
        h = dict(kwargs.pop('headers', {}) or {})
        target = h.pop('X-Demo-Role', 'viewer')
        self._login(target)
        h['X-CSRF-Token'] = self.csrf
        return self.inner.request(method, path, headers=h, **kwargs)

    def get(self, path, **kw):
        return self._request('GET', path, **kw)

    def post(self, path, **kw):
        return self._request('POST', path, **kw)

    def patch(self, path, **kw):
        return self._request('PATCH', path, **kw)

    def delete(self, path, **kw):
        return self._request('DELETE', path, **kw)

    def put(self, path, **kw):
        return self._request('PUT', path, **kw)

    def __getattr__(self, key):
        return getattr(self.inner, key)
