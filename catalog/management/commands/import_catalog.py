"""Create products from the author's folder (or Google Drive zip) and attach files.

The stand this command fills is the same one the shop sells from:

* one product per row of ``products.csv`` (cp1251 or utf-8, ``;`` or ``,``);
* photos lying in the product folder become the gallery, first file is the cover;
* the single PDF goes to private storage under the product;
* a combo does not keep copies of those PDFs — it is linked to the toys whose
  own PDF names match the files in the combo folder, and the buyer receives
  each toy's file.

Folders without a price row are not created. A product is published only when a
buyer would actually receive a PDF.
"""

import csv
import io
import re
import unicodedata
import zipfile
from pathlib import Path

from django.core.files import File
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog.models import ComboItem, Product, ProductImage
from catalog.validators import MAX_IMAGE_BYTES

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
# The sheet and the folders disagree on three slugs. The folder name is the page address.
SLUG_ALIASES = {
    "polosatiy-usatiy": "polosatyi-usatyi",
    "loshadka": "loshadki",
    "mimi-bibbl": "mini-bibbl",
}
YES = {"да", "yes", "true", "1"}


def natural_key(name: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def pdf_stem(name: str) -> str:
    """``МК Добрый пёс.pdf.pdf`` and ``МК Добрый пёс.pdf`` become the same key."""
    stem = unicodedata.normalize("NFC", Path(name).stem).lower().replace("ё", "е")
    stem = re.sub(r"\.pdf$", "", stem)
    stem = re.sub(r"^мк\s*", "", stem)
    return re.sub(r"[^a-zа-я0-9]+", "", stem)


def _decode_csv(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CommandError("products.csv не читается ни как UTF-8, ни как cp1251")


def read_sheet(raw: bytes) -> list[dict]:
    text = _decode_csv(raw)
    delimiter = ";" if text.splitlines()[0].count(";") >= 3 else ","
    rows = list(csv.DictReader(io.StringIO(text), delimiter=delimiter))
    if not rows or "папка" not in rows[0] or "цена" not in rows[0]:
        raise CommandError("В products.csv нет колонок «папка» и «цена»")
    return rows


def _optional_int(value: str):
    value = (value or "").strip()
    if not value:
        return None
    return int(value)


class _Folder:
    def __init__(self, names: list[str]):
        self.names = names

    def open(self, name: str):
        raise NotImplementedError

    def size(self, name: str) -> int:
        raise NotImplementedError


class _DirFolder(_Folder):
    def __init__(self, path: Path):
        super().__init__([item.name for item in path.iterdir() if item.is_file()])
        self.path = path

    def open(self, name: str):
        return (self.path / name).open("rb")

    def size(self, name: str) -> int:
        return (self.path / name).stat().st_size


class _ZipFolder(_Folder):
    def __init__(self, archive: zipfile.ZipFile, members: list[zipfile.ZipInfo]):
        super().__init__([Path(info.filename).name for info in members])
        self.archive = archive
        self._by_name = {Path(info.filename).name: info for info in members}

    def open(self, name: str):
        return self.archive.open(self._by_name[name])

    def size(self, name: str) -> int:
        return self._by_name[name].file_size


def open_tree(source: str, zip_path: str):
    """Return ``(folders by slug, csv bytes)`` from a directory or a Google Drive zip."""
    if zip_path:
        archive = zipfile.ZipFile(zip_path)
        csv_members = [
            info
            for info in archive.infolist()
            if Path(info.filename).name == "products.csv" and not info.is_dir()
        ]
        if len(csv_members) != 1:
            raise CommandError("В архиве должен быть один products.csv")
        root = str(Path(csv_members[0].filename).parent).replace("\\", "/")
        prefix = "" if root == "." else root + "/"
        grouped: dict[str, list[zipfile.ZipInfo]] = {}
        for info in archive.infolist():
            if info.is_dir() or not info.filename.startswith(prefix):
                continue
            rest = info.filename[len(prefix) :]
            parts = [part for part in rest.split("/") if part]
            if len(parts) != 2 or parts[0].startswith("."):
                continue
            grouped.setdefault(parts[0], []).append(info)
        folders = {slug: _ZipFolder(archive, members) for slug, members in grouped.items()}
        return folders, archive.read(csv_members[0])

    root = Path(source)
    if not root.is_dir():
        raise CommandError(f"Папка не найдена: {root}")
    if not (root / "products.csv").is_file():
        children = [path for path in root.iterdir() if (path / "products.csv").is_file()]
        if len(children) != 1:
            raise CommandError("Рядом с папками нужен один products.csv")
        root = children[0]
    folders = {
        path.name: _DirFolder(path)
        for path in root.iterdir()
        if path.is_dir() and not path.name.startswith(".")
    }
    return folders, (root / "products.csv").read_bytes()


class Command(BaseCommand):
    help = "Создать мастер-классы из папки автора (или zip) и прикрепить фото и PDF."

    def add_arguments(self, parser):
        parser.add_argument("--source", help="Папка с products.csv и подпапками")
        parser.add_argument("--zip", help="Zip-копия Google Диска")
        parser.add_argument(
            "--overwrite", action="store_true", help="Заменить уже прикреплённый PDF"
        )
        parser.add_argument(
            "--archive-others",
            action="store_true",
            help="Убрать из каталога товары, которых нет в этой таблице",
        )

    def handle(self, *args, source, zip, overwrite, archive_others, **options):
        if bool(source) == bool(zip):
            raise CommandError("Укажите ровно один аргумент: --source или --zip")
        folders, raw = open_tree(source, zip)
        rows = read_sheet(raw)
        notes: list[str] = []
        slugs = []
        singles: dict[str, str] = {}

        for position, row in enumerate(rows):
            raw_slug = (row.get("папка") or "").strip()
            slug = SLUG_ALIASES.get(raw_slug, raw_slug)
            if slug != raw_slug:
                notes.append(f"{raw_slug}: в таблице опечатка, взята папка {slug}")
            if slug not in folders:
                notes.append(f"{raw_slug}: папки нет, товар не создан")
                continue
            product = self._upsert(slug, row, position)
            slugs.append(slug)
            self.stdout.write(f"{position + 1}/{len(rows)} {slug}")
            self.stdout.flush()
            self._attach(product, folders[slug], overwrite=overwrite, notes=notes)
            pdfs = [name for name in folders[slug].names if name.lower().endswith(".pdf")]
            if len(pdfs) == 1 and not product.is_combo:
                singles[pdf_stem(pdfs[0])] = slug

        known = set(slugs)
        for slug in sorted(set(folders) - known):
            notes.append(f"{slug}: папки нет в таблице, товар не создан")

        self._link_combos(rows, folders, singles, notes)
        self._publish(slugs, notes)
        archived = 0
        if archive_others:
            archived = (
                Product.objects.filter(status=Product.Status.PUBLISHED)
                .exclude(slug__in=slugs)
                .update(status=Product.Status.ARCHIVED)
            )

        published = Product.objects.filter(slug__in=slugs, status=Product.Status.PUBLISHED).count()
        with_pdf = Product.objects.filter(slug__in=slugs).exclude(pdf_file="").count()
        self.stdout.write(
            self.style.SUCCESS(
                f"Готово: в таблице {len(rows)}, создано или обновлено {len(slugs)}, "
                f"опубликовано {published}, с собственным PDF {with_pdf}, "
                f"убрано из каталога {archived}"
            )
        )
        for note in notes:
            self.stdout.write(self.style.WARNING(note))

    def _upsert(self, slug: str, row: dict, position: int) -> Product:
        price = _optional_int(row.get("цена", ""))
        if not price or price <= 0:
            raise CommandError(f"{slug}: цена должна быть целым числом рублей")
        videos = _optional_int(row.get("видео", "")) or 0
        fields = {
            "title": (row.get("название") or slug).strip()[:200],
            "description": (row.get("описание") or "").strip(),
            "base_price": price * 100,
            "is_combo": (row.get("комбо") or "").strip().lower() in YES,
            "height_cm": _optional_int(row.get("высота_см", "")),
            "length_cm": _optional_int(row.get("длина_см", "")),
            "construction": (row.get("как_вяжется") or "").strip()[:300],
            "clothing_included": (row.get("одежда") or "").strip().lower() in YES,
            "videos_count": videos,
            "sort_order": position,
        }
        product, _created = Product.objects.get_or_create(
            slug=slug,
            defaults={**fields, "status": Product.Status.DRAFT},
        )
        for name, value in fields.items():
            setattr(product, name, value)
        product.save()
        return product

    def _attach(self, product: Product, folder: _Folder, *, overwrite: bool, notes: list[str]):
        images = sorted(
            (
                name
                for name in folder.names
                if Path(name).suffix.lower() in IMAGE_SUFFIXES | {".ipeg", ".heic"}
            ),
            key=natural_key,
        )
        known = set(product.images.values_list("alt", flat=True))
        has_cover = product.images.filter(is_cover=True).exists()
        position = product.images.count()
        for name in images:
            suffix = Path(name).suffix.lower()
            if suffix == ".heic":
                notes.append(f"{product.slug}: {name} пропущен, HEIC сайт не принимает")
                continue
            if folder.size(name) > MAX_IMAGE_BYTES:
                notes.append(f"{product.slug}: {name} больше 15 МБ, фото пропущено")
                continue
            if name in known:
                continue
            store_as = name
            with folder.open(name) as handle:
                if suffix == ".ipeg":
                    if handle.read(3) != b"\xff\xd8\xff":
                        notes.append(f"{product.slug}: {name} не JPEG, фото пропущено")
                        continue
                    handle.seek(0)
                    store_as = f"{Path(name).stem}.jpg"
                image = ProductImage(
                    product=product,
                    alt=name[:200],
                    position=position,
                    is_cover=not has_cover and position == product.images.count(),
                )
                # Assign the file and save the row once. Saving the field first
                # marks it committed, and the row then skips the webp copies.
                image.image = File(handle, name=store_as)
                try:
                    image.save()
                except OSError as exc:
                    notes.append(f"{product.slug}: {name} не открылось как фото ({exc})")
                    continue
            has_cover = True
            position += 1

        pdfs = sorted(
            (name for name in folder.names if name.lower().endswith(".pdf")), key=natural_key
        )
        if product.is_combo or len(pdfs) != 1:
            return
        if product.pdf_file and not overwrite:
            return
        with folder.open(pdfs[0]) as handle:
            if handle.read(5) != b"%PDF-":
                notes.append(f"{product.slug}: {pdfs[0]} не PDF, файл не прикреплён")
                return
            handle.seek(0)
            product.pdf_file.save(pdfs[0], File(handle), save=False)
        product.save(update_fields=["pdf_file"])

    def _link_combos(self, rows, folders, singles, notes):
        for row in rows:
            slug = SLUG_ALIASES.get(
                (row.get("папка") or "").strip(), (row.get("папка") or "").strip()
            )
            if (row.get("комбо") or "").strip().lower() not in YES or slug not in folders:
                continue
            product = Product.objects.get(slug=slug)
            pdfs = sorted(
                (name for name in folders[slug].names if name.lower().endswith(".pdf")),
                key=natural_key,
            )
            linked = []
            for index, name in enumerate(pdfs):
                part_slug = singles.get(pdf_stem(name))
                if not part_slug:
                    notes.append(f"{slug}: файл «{name}» не совпал ни с одним мастер-классом")
                    continue
                part = Product.objects.get(slug=part_slug)
                ComboItem.objects.update_or_create(
                    combo=product, item=part, defaults={"position": index}
                )
                linked.append(part_slug)
            missing = set(
                ComboItem.objects.filter(combo=product).values_list("item__slug", flat=True)
            ) - set(linked)
            if missing and pdfs:
                ComboItem.objects.filter(combo=product, item__slug__in=missing).delete()

    def _publish(self, slugs, notes):
        for product in Product.objects.filter(slug__in=slugs).prefetch_related("combo_items__item"):
            if product.is_combo:
                parts = [row.item for row in product.combo_items.all()]
                ready = bool(parts) and all(part.pdf_file for part in parts)
            else:
                ready = bool(product.pdf_file)
            ready = ready and product.images.exists()
            new_status = Product.Status.PUBLISHED if ready else Product.Status.DRAFT
            if product.status != new_status:
                product.status = new_status
                with transaction.atomic():
                    product.save(update_fields=["status"])
            if not ready:
                notes.append(f"{product.slug}: оставлен черновиком, покупателю нечего отдать")
