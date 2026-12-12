# gkg-lite

A small downloader and parser for the [GDELT](https://www.gdeltproject.org/) Global Knowledge Graph (GKG) 2.1 files, published every 15 minutes. One dependency (`httpx`), no pandas.

## Quickstart

Requires Python 3.10 or newer. Run the commands inside the project folder (the one containing `pyproject.toml`).

**Windows (PowerShell or Windows Terminal)**

```powershell
py -m venv .venv
.venv\Scripts\python.exe -m pip install .
.venv\Scripts\python.exe examples\quickstart.py
```

**Linux / macOS**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python examples/quickstart.py
```

The first command creates a separate Python environment in `.venv`. `pip install .` installs the package from the current folder (the `.`) together with `httpx` into that environment, so that `import gkglite` works.

## Usage in your own code

This is Python code. Save it in a `.py` file; do not paste it into the terminal.

```python
from gkglite import GkgFetcher, filter_by_keywords

with GkgFetcher() as fetcher:
    records = fetcher.fetch_latest()

for record in filter_by_keywords(records, ["Siemens"]):
    print(record.url)
```

## Features

- Typed records: themes, persons, organizations, locations, tone, amounts, quotations
- Walks back to earlier 15-minute slots if the newest file is not available yet
- Whole-word keyword filtering

## Limitations

- GKG 2.1 only (no events or mentions tables)
- Downloads use plain HTTP and are not checksum-verified
- A whole file is held in memory

Format: [GKG 2.1 codebook](http://data.gdeltproject.org/documentation/GDELT-Global_Knowledge_Graph_Codebook-V2.1.pdf). Data is provided by the GDELT Project; please cite it when you use the data. This project is not affiliated with GDELT.

## Development

Windows:

```powershell
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m pytest
```

Linux / macOS: use `.venv/bin/python` instead.

## License

MIT, see [LICENSE](LICENSE).
