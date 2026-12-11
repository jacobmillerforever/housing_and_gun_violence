"""Make lightweight landing-page images from the three published Hamlin aerials."""
from pathlib import Path

from PIL import Image


def main():
    site = Path(__file__).resolve().parent
    source = site.parents[1] / "paper/replication/data/aerials"
    assets = site / "dist/assets"
    assets.mkdir(parents=True, exist_ok=True)
    for year in (2019, 2020, 2021):
        with Image.open(source / f"1336-n-hamlin-ave-{year}.png") as image:
            image.convert("RGB").save(assets / f"hamlin-{year}.webp", quality=86, method=6)


if __name__ == "__main__":
    main()
