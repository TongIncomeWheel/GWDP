"""The few Firestore calls the OAuth store makes, kept in a plain dict."""

from google.cloud import firestore


class _Snapshot:
    def __init__(self, id_, value):
        self.id, self._value, self.exists = id_, value, value is not None

    def to_dict(self):
        return self._value


class _Document:
    def __init__(self, data, collection, id_):
        self.data, self.key, self.id = data, (collection, id_), id_

    async def get(self):
        return _Snapshot(self.id, self.data.get(self.key))

    async def set(self, value):
        self.data[self.key] = value

    async def delete(self):
        self.data.pop(self.key, None)


class _Collection:
    def __init__(self, data, name):
        self.data, self.name = data, name

    def document(self, id_):
        assert "/" not in id_
        return _Document(self.data, self.name, id_)


class FakeFirestore(firestore.AsyncClient):
    def __init__(self, data=None):
        self.data = {} if data is None else data

    def collection(self, name):
        return _Collection(self.data, name)

    def close(self):
        pass
