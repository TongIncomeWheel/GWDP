"""The few Google Sheets calls the sync makes, following Google's rules for null, "" and sheet size."""

import json
import re
from urllib.parse import unquote

import httpx


def _column(letters):
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter) - 64
    return index - 1


class FakeSheets:
    def __init__(self):
        self.tabs = {"Sheet1": {}}  # tab -> {(row, column): value}
        self.size = {"Sheet1": [1000, 26]}
        self.calls = []
        self.fail = None

    def rows(self, tab):
        """The tab as a list of {heading: value}, without the empty cells."""
        cells = self.tabs[tab]
        last = max((row for row, _ in cells), default=0)
        heads = {c: v for (r, c), v in cells.items() if r == 1}
        return [{h: cells[r, c] for c, h in heads.items() if (r, c) in cells} for r in range(2, last + 1)]

    def _parse(self, a1):
        tab, rest = re.fullmatch(r"'([^']+)'!(.+)", a1).groups()
        return tab, rest

    def __call__(self, request):
        self.calls.append(request)
        assert request.headers["authorization"] == "Bearer fake-google-token"
        if self.fail:
            return httpx.Response(self.fail, json={"error": "private detail"})
        path = unquote(request.url.path).split("/spreadsheets/")[1]
        body = json.loads(request.content) if request.content else {}
        if path.endswith("/values:batchUpdate"):
            assert body["valueInputOption"] == "RAW"
            for item in body["data"]:
                self._write(item)
            return httpx.Response(200, json={})
        if path.endswith(":batchUpdate"):
            return httpx.Response(200, json={"replies": [self._change(r) for r in body["requests"]]})
        if "/values/" in path:
            return httpx.Response(200, json=self._read(path.split("/values/")[1]))
        return httpx.Response(200, json={"sheets": [{"properties": self._properties(t)} for t in self.tabs]})

    def _properties(self, tab):
        rows, columns = self.size[tab]
        return {
            "title": tab,
            "sheetId": list(self.tabs).index(tab),
            "gridProperties": {"rowCount": rows, "columnCount": columns},
        }

    def _change(self, change):
        if "addSheet" in change:
            wanted = change["addSheet"]["properties"]
            assert wanted["title"] not in self.tabs
            self.tabs[wanted["title"]] = {}
            grid = wanted["gridProperties"]
            self.size[wanted["title"]] = [grid["rowCount"], grid["columnCount"]]
            return {"addSheet": {"properties": self._properties(wanted["title"])}}
        more = change["appendDimension"]
        tab = list(self.tabs)[more["sheetId"]]
        self.size[tab][more["dimension"] == "COLUMNS"] += more["length"]
        return {}

    def _write(self, item):
        tab, start = self._parse(item["range"])
        row, column = int(start[1:]), _column(start[0])
        for value in item["values"][0]:
            assert row <= self.size[tab][0] and column < self.size[tab][1], "outside the sheet"
            if value == "":
                self.tabs[tab].pop((row, column), None)
            elif value is not None:
                self.tabs[tab][row, column] = value
            column += 1

    def _read(self, a1):
        tab, rest = self._parse(a1)
        cells = self.tabs[tab]
        if rest == "1:1":
            line = {c: v for (r, c), v in cells.items() if r == 1}
        else:
            column = _column(rest.split("2:")[0])
            line = {r - 2: v for (r, c), v in cells.items() if c == column and r >= 2}
        if not line:
            return {}
        return {"values": [[line.get(i, "") for i in range(max(line) + 1)]]}
