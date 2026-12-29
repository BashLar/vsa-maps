import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import osmium


def parse_maxspeed(value: str):
    if not value:
        return None
    s = value.strip().lower()
    if s in ("none", "signals", "variable"):
        return None
    m = re.match(r"^(\d+)", s)
    if not m:
        return None
    speed = int(m.group(1))
    if "mph" in s:
        speed = round(speed * 1.60934)
    return speed if 5 <= speed <= 200 else None


def download_file(url: str, dest: Path):
    cmd = [
        "curl",
        "-4",
        "-f",
        "-L",
        "--retry", "5",
        "--retry-delay", "5",
        "--retry-all-errors",
        "-o", str(dest),
        url,
    ]
    subprocess.run(cmd, check=True)


class RoadHandler(osmium.SimpleHandler):
    def __init__(self, conn: sqlite3.Connection):
        super().__init__()
        self.conn = conn
        self.cur = conn.cursor()
        self.batch_segments = []
        self.batch_rtree = []
        self.next_id = 1
        self.allowed_highways = {
            "motorway", "motorway_link",
            "trunk", "trunk_link",
            "primary", "primary_link",
            "secondary", "secondary_link",
            "tertiary", "tertiary_link",
            "unclassified", "residential",
            "living_street", "service", "road",
        }

    def way(self, w):
        highway = w.tags.get("highway")
        if not highway or highway not in self.allowed_highways:
            return
        maxspeed = parse_maxspeed(w.tags.get("maxspeed"))
        if maxspeed is None:
            return

        nodes = list(w.nodes)
        for i in range(len(nodes) - 1):
            n1, n2 = nodes[i], nodes[i + 1]
            if not (n1.location.valid() and n2.location.valid()):
                continue
            lat1, lon1 = n1.location.lat, n1.location.lon
            lat2, lon2 = n2.location.lat, n2.location.lon
            seg_id = self.next_id
            self.next_id += 1

            self.batch_segments.append(
                (seg_id, w.id, highway, maxspeed, lat1, lon1, lat2, lon2)
            )
            self.batch_rtree.append(
                (seg_id, min(lat1, lat2), max(lat1, lat2), min(lon1, lon2), max(lon1, lon2))
            )

        if len(self.batch_segments) >= 10000:
            self.flush()

    def flush(self):
        if not self.batch_segments:
            return
        self.cur.executemany(
            """
            INSERT INTO road_segments (id, osm_way_id, highway, maxspeed_kmh, lat1, lon1, lat2, lon2)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            self.batch_segments,
        )
        self.cur.executemany(
            """
            INSERT INTO road_rtree (id, min_lat, max_lat, min_lon, max_lon)
            VALUES (?, ?, ?, ?, ?)
            """,
            self.batch_rtree,
        )
        self.batch_segments.clear()
        self.batch_rtree.clear()


def init_db(db_path: Path, region_id: str, region_name: str, pbf_url: str) -> sqlite3.Connection:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode = OFF;")
    cur.execute("PRAGMA synchronous = OFF;")
    cur.execute(
        """
        CREATE TABLE road_segments (
            id INTEGER PRIMARY KEY,
            osm_way_id INTEGER NOT NULL,
            highway TEXT,
            maxspeed_kmh INTEGER,
            lat1 REAL NOT NULL,
            lon1 REAL NOT NULL,
            lat2 REAL NOT NULL,
            lon2 REAL NOT NULL
        );
        """
    )
    cur.execute(
        """
        CREATE VIRTUAL TABLE road_rtree USING rtree(
            id, min_lat, max_lat, min_lon, max_lon
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    cur.executemany(
        "INSERT INTO metadata (key, value) VALUES (?, ?)",
        [
            ("region_id", region_id),
            ("region_name", region_name),
            ("source_url", pbf_url),
        ],
    )
    conn.commit()
    return conn


def compute_and_store_bbox(conn: sqlite3.Connection):
    cur = conn.cursor()
    cur.execute("SELECT MIN(min_lat), MAX(max_lat), MIN(min_lon), MAX(max_lon) FROM road_rtree;")
    row = cur.fetchone()
    if not row or any(v is None for v in row):
        return None
    bbox = {
        "min_lat": round(float(row[0]), 6),
        "max_lat": round(float(row[1]), 6),
        "min_lon": round(float(row[2]), 6),
        "max_lon": round(float(row[3]), 6),
    }
    cur.executemany(
        "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
        [(k, str(v)) for k, v in bbox.items()],
    )
    conn.commit()
    return bbox


def load_existing_manifest(repo: str, release_tag: str) -> dict:
    if not repo:
        return {}
    url = f"https://github.com/{repo}/releases/download/{release_tag}/manifest.json"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {r["id"]: r for r in data.get("regions", []) if "id" in r}
    except (urllib.error.URLError, json.JSONDecodeError):
        return {}


def main():
    if len(sys.argv) < 3:
        print("Usage: python scripts/build_region.py regions.json dist")
        sys.exit(1)

    regions_file = Path(sys.argv[1])
    out_dir = Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path("tmp_pbf")
    tmp_dir.mkdir(parents=True, exist_ok=True)

    with open(regions_file, "r", encoding="utf-8") as f:
        config = json.load(f)

    all_regions = config["regions"] if isinstance(config, dict) and "regions" in config else config
    target_region = os.environ.get("TARGET_REGION", "").strip()
    release_tag = os.environ.get("RELEASE_TAG", "latest")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()

    if target_region:
        regions_to_build = [r for r in all_regions if r.get("id") == target_region]
        if not regions_to_build:
            print(f"Error: region id '{target_region}' not found in {regions_file}")
            sys.exit(1)
        manifest_map = load_existing_manifest(repo, release_tag)
    else:
        regions_to_build = all_regions
        manifest_map = {}

    for r in regions_to_build:
        region_id = r["id"]
        name = r.get("name", region_id)
        pbf_url = r["pbf_url"]
        pbf_path = tmp_dir / f"{region_id}.osm.pbf"
        db_filename = f"{region_id}.db3"
        db_path = out_dir / db_filename

        print(f"Downloading {name} from {pbf_url}...")
        download_file(pbf_url, pbf_path)

        print(f"Building {db_path}...")
        conn = init_db(db_path, region_id, name, pbf_url)
        handler = RoadHandler(conn)
        handler.apply_file(str(pbf_path), locations=True)
        handler.flush()
        bbox = compute_and_store_bbox(conn)
        conn.commit()
        conn.close()

        size_bytes = db_path.stat().st_size
        entry = {
            "id": region_id,
            "name": name,
            "file": db_filename,
            "size_bytes": size_bytes,
        }
        if bbox:
            entry["bbox"] = bbox

        manifest_map[region_id] = entry
        print(f"Done: {db_filename} ({size_bytes} bytes, bbox={bbox})")

    manifest_path = out_dir / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "release_tag": release_tag,
                "regions": list(manifest_map.values()),
            },
            f,
            indent=2,
            ensure_ascii=False,
        )
    print(f"Generated {manifest_path}")


if __name__ == "__main__":
    main()
