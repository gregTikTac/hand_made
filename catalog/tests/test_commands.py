"""Management commands: seed_demo and import_media."""

from io import StringIO
from pathlib import Path

import pytest
from django.core.files.storage import storages
from django.core.management import call_command
from django.core.management.base import CommandError

from catalog.factories import MINIMAL_PDF, ProductFactory, make_image_bytes
from catalog.models import Product

pytestmark = pytest.mark.django_db


def run(name, *args, **kwargs) -> str:
    out = StringIO()
    call_command(name, *args, stdout=out, **kwargs)
    return out.getvalue()


class TestSeedDemo:
    def test_creates_requested_count_with_media(self, settings):
        settings.DEBUG = True
        output = run("seed_demo", count=12)
        assert "Всего товаров: 12" in output
        assert Product.objects.count() == 12
        assert Product.objects.published().count() == 12
        assert Product.objects.filter(is_combo=True).exists()
        for product in Product.objects.with_images():
            assert product.cover is not None
            assert product.pdf_file
            assert storages["private"].exists(product.pdf_file.name)

    def test_is_idempotent(self, settings):
        settings.DEBUG = True
        run("seed_demo", count=6)
        output = run("seed_demo", count=6)
        assert "Создано: 0" in output
        assert Product.objects.count() == 6

    def test_first_products_come_from_sample_csv(self, settings):
        settings.DEBUG = True
        run("seed_demo", count=5)
        assert Product.objects.get(slug="lisichka").base_price == 45000
        assert Product.objects.get(slug="plyushevye-kopytca").is_combo is True

    def test_sample_products_use_demo_pix(self, settings):
        cover = Path(settings.BASE_DIR) / "demo_pix" / "photos" / "photo_1@29-10-2026_16-55-04.jpg"
        if not cover.is_file():
            pytest.skip("demo_pix is not in the workspace")
        settings.DEBUG = True
        run("seed_demo", count=4)
        lisichka = Product.objects.get(slug="lisichka")
        names = list(lisichka.images.order_by("position").values_list("alt", flat=True))
        assert names[0] == "photo_1@29-10-2026_16-55-04.jpg"
        assert len(names) == 7
        assert lisichka.images.get(is_cover=True).alt == names[0]
        sheep = Product.objects.get(slug="zabavnye-ovechki")
        assert sheep.images.count() == 9
        assert Product.objects.get(slug="kozlyonok-borya").images.count() == 7
        assert Product.objects.get(slug="plyushevye-kopytca").images.count() == 10
        output = run("seed_demo", count=4)
        assert "Галерей обновлено: 0" in output
        assert lisichka.images.count() == 7

    def test_refuses_to_run_without_debug(self, settings):
        settings.DEBUG = False
        with pytest.raises(CommandError):
            run("seed_demo", count=3)
        assert Product.objects.count() == 0


@pytest.fixture
def media_tree(tmp_path):
    folder = tmp_path / "src" / "lisichka"
    (folder / "photos").mkdir(parents=True)
    for number in (10, 2, 1):
        (folder / "photos" / f"photo_{number}.jpg").write_bytes(make_image_bytes())
    (folder / "materials.png").write_bytes(make_image_bytes(fmt="PNG"))
    (folder / "schema.pdf").write_bytes(MINIMAL_PDF)
    (tmp_path / "src" / "unknown-slug").mkdir()
    return tmp_path / "src"


class TestImportMedia:
    def test_attaches_photos_materials_and_pdf(self, media_tree):
        product = ProductFactory(slug="lisichka", pdf_file=None, status=Product.Status.DRAFT)
        output = run("import_media", source=str(media_tree))
        product.refresh_from_db()
        images = list(product.images.order_by("position"))
        assert [image.alt for image in images] == ["photo_1.jpg", "photo_2.jpg", "photo_10.jpg"]
        assert [image.is_cover for image in images] == [True, False, False]
        assert product.materials_image
        assert product.pdf_file and storages["private"].exists(product.pdf_file.name)
        assert "не найдено товаров 1" in output

    def test_is_idempotent(self, media_tree):
        product = ProductFactory(slug="lisichka", pdf_file=None, status=Product.Status.DRAFT)
        run("import_media", source=str(media_tree))
        run("import_media", source=str(media_tree))
        assert product.images.count() == 3

    def test_existing_pdf_kept_unless_overwrite(self, media_tree):
        product = ProductFactory(slug="lisichka")
        original = product.pdf_file.name
        run("import_media", source=str(media_tree))
        product.refresh_from_db()
        assert product.pdf_file.name == original
        run("import_media", source=str(media_tree), overwrite=True)
        product.refresh_from_db()
        assert product.pdf_file.name != original

    def test_dry_run_writes_nothing(self, media_tree):
        product = ProductFactory(slug="lisichka", pdf_file=None, status=Product.Status.DRAFT)
        output = run("import_media", source=str(media_tree), dry_run=True)
        assert "dry-run" in output
        assert product.images.count() == 0

    def test_missing_source_is_an_error(self, tmp_path):
        with pytest.raises(CommandError):
            run("import_media", source=str(tmp_path / "nope"))


def _write_catalog(root: Path):
    """Two toys and a combo, plus a sheet slug that only matches after the alias."""
    sheet = (
        "папка;название;цена;комбо;высота_см;длина_см;видео;как_вяжется;одежда;описание\n"
        "lis;Мастер-класс «Лис»;450;нет;20;;1;Цельновязаный;да;Подробный мастер-класс лиса\n"
        "tom;Мастер-класс «Том»;380;нет;30;;;;нет;Мастер-класс тома\n"
        "mimi-bibbl;Мастер-класс «Мини»;400;нет;15;;;;нет;Маленький\n"
        "para;Мастер-класс «Лис и Том»;800;да;;;;нет;Набор\n"
    )
    root.mkdir()
    (root / "products.csv").write_bytes(sheet.encode("cp1251"))
    for slug, pdf, photos in (
        ("lis", "МК Лис.pdf", ["02.jpg", "01.jpg"]),
        ("tom", "МК Том.pdf", ["01.png"]),
        ("mini-bibbl", "МК Мини.pdf", ["01.ipeg"]),
        ("para", None, ["01.jpg"]),
    ):
        folder = root / slug
        folder.mkdir()
        if pdf:
            (folder / pdf).write_bytes(MINIMAL_PDF)
        for photo in photos:
            data = make_image_bytes(fmt="PNG" if photo.endswith(".png") else "JPEG")
            (folder / photo).write_bytes(data)
    (root / "para").joinpath("МК Лис.pdf").write_bytes(MINIMAL_PDF)
    (root / "para").joinpath("МК Том.pdf").write_bytes(MINIMAL_PDF)
    (root / "lis" / "skip.heic").write_bytes(b"not-heic")
    (root / "bez-ceny").mkdir()
    (root / "bez-ceny" / "МК Без цены.pdf").write_bytes(MINIMAL_PDF)


class TestImportCatalog:
    def test_creates_products_links_combo_and_archives_the_rest(self, tmp_path):
        _write_catalog(tmp_path / "src")
        leftover = ProductFactory(slug="ezhik-5", title="Мастер-класс «Ёжик 5»")
        output = run(
            "import_catalog", source=str(tmp_path / "src"), archive_others=True, overwrite=True
        )
        lis = Product.objects.get(slug="lis")
        assert lis.base_price == 45000
        assert lis.status == Product.Status.PUBLISHED
        assert lis.clothing_included is True
        assert lis.videos_count == 1
        assert lis.pdf_file and storages["private"].exists(lis.pdf_file.name)
        assert [image.alt for image in lis.images.order_by("position")] == ["01.jpg", "02.jpg"]
        assert lis.images.get(is_cover=True).alt == "01.jpg"
        mini = Product.objects.get(slug="mini-bibbl")
        assert mini.title == "Мастер-класс «Мини»"
        assert mini.images.count() == 1
        combo = Product.objects.get(slug="para")
        assert combo.is_combo and not combo.pdf_file
        assert list(
            combo.combo_items.order_by("position").values_list("item__slug", flat=True)
        ) == [
            "lis",
            "tom",
        ]
        assert combo.status == Product.Status.PUBLISHED
        leftover.refresh_from_db()
        assert leftover.status == Product.Status.ARCHIVED
        assert "bez-ceny: папки нет в таблице" in output
        assert "HEIC" in output
        assert Product.objects.filter(slug="bez-ceny").count() == 0
