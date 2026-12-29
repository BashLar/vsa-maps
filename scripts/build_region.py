name: Build Regional Map Databases

on:
  workflow_dispatch:
  schedule:
    - cron: "0 3 1 * *"

permissions:
  contents: write

jobs:
  build-and-release:
    runs-on: ubuntu-latest

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Install dependencies
        run: |
          python -m pip install --upgrade pip
          pip install osmium

      - name: Build .db3 files and manifest.json
        env:
          RELEASE_TAG: latest
        run: |
          python scripts/build_region.py regions.json dist

      - name: Publish to GitHub Release (latest)
        uses: softprops/action-gh-release@v2
        with:
          tag_name: latest
          name: "VSA Maps - Latest"
          body: "Automated OpenStreetMap road speed-limit SQLite databases for VehicleSpeedAudit."
          files: |
            dist/*.db3
            dist/manifest.json
