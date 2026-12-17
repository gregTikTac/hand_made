"""Order completion page and the order-lookup recovery form."""

from io import BytesIO

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.urls import reverse
from pypdf import PdfReader, PdfWriter

from catalog.factories import ProductFactory
from catalog.pricing import get_price
from delivery.services import links_for_order
from orders.services import place_order, transition

pytestmark = pytest.mark.django_db

LAST_ORDER_KEY = "last_order_id"


def real_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=400)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def paid_order(product, email="buyer@example.com"):
    product.pdf_file.save("schema.pdf", ContentFile(real_pdf()), save=True)
    order = place_order(
        products=[product],
        seen={product.pk: get_price(product).final},
        email=email,
        marketing=False,
        ip="127.0.0.1",
        user_agent="test",
    )
    transition(order, "pay")
    transition(order, "succeeded")
    return order


@pytest.fixture(autouse=True)
def _clear_rate_limit():
    cache.clear()
    yield
    cache.clear()


class TestDonePage:
    def test_done_redirects_when_no_order_in_session(self, client):
        response = client.get(reverse("orders:done"))
        assert response.status_code == 302
        assert response.url == reverse("orders:cart")

    def test_done_page_shows_download_links_for_paid_order(self, client):
        order = paid_order(ProductFactory())
        links = links_for_order(order)
        assert len(links) == 1

        session = client.session
        session[LAST_ORDER_KEY] = str(order.pk)
        session.save()

        response = client.get(reverse("orders:done"))
        assert response.status_code == 200
        body = response.content.decode()
        assert "Ваши файлы" in body
        assert "Скачать" in body
        assert links[0]["url"] in body
        assert reverse("orders:lookup") in body

    def test_done_page_shows_preorder_state_without_files(self, client):
        product = ProductFactory()
        product.pdf_file.delete(save=True)
        product.refresh_from_db()
        order = place_order(
            products=[product],
            seen={product.pk: get_price(product).final},
            email="buyer@example.com",
            marketing=False,
            ip="127.0.0.1",
            user_agent="test",
        )
        transition(order, "pay")
        transition(order, "succeeded")

        session = client.session
        session[LAST_ORDER_KEY] = str(order.pk)
        session.save()

        response = client.get(reverse("orders:done"))
        assert response.status_code == 200
        body = response.content.decode()
        assert "Файлов для скачивания пока нет" in body
        assert "Ваши файлы" not in body
        assert reverse("orders:lookup") in body

    def test_done_page_shows_waiting_state_when_files_not_ready(self, client):
        order = paid_order(ProductFactory())
        # Do not generate links: done page should show the "preparing" state.
        session = client.session
        session[LAST_ORDER_KEY] = str(order.pk)
        session.save()

        response = client.get(reverse("orders:done"))
        assert response.status_code == 200
        body = response.content.decode()
        assert "Файлы готовятся" in body
        assert 'http-equiv="refresh"' in body


class TestLookupPage:
    def test_lookup_renders_form(self, client):
        response = client.get(reverse("orders:lookup"))
        assert response.status_code == 200
        assert "Найти мой заказ" in response.content.decode()

    def test_lookup_shows_links_for_valid_paid_order(self, client):
        order = paid_order(ProductFactory())
        links_for_order(order)

        response = client.post(
            reverse("orders:lookup"),
            {"email": "buyer@example.com", "number": order.number},
        )
        assert response.status_code == 200
        body = response.content.decode()
        assert "Ваши файлы" in body
        assert "Скачать" in body

    def test_lookup_returns_no_links_for_invalid_order(self, client):
        response = client.post(
            reverse("orders:lookup"),
            {"email": "nobody@example.com", "number": "NOPE"},
        )
        assert response.status_code == 200
        body = response.content.decode()
        assert "Ваши файлы" not in body
        assert "правильность" in body

    def test_lookup_rate_limits_after_five_attempts(self, client):
        for i in range(6):
            response = client.post(
                reverse("orders:lookup"),
                {"email": f"try{i}@example.com", "number": "NOPE"},
            )
        assert response.status_code == 200
        body = response.content.decode()
        assert "Слишком много попыток" in body

    def test_lookup_download_link_actually_serves_pdf(self, client):
        order = paid_order(ProductFactory())
        links = links_for_order(order)

        response = client.get(links[0]["url"].removeprefix("http://testserver"))
        assert response.status_code == 200
        assert response["Content-Type"] == "application/pdf"
        text = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(BytesIO(b"".join(response.streaming_content))).pages
        )
        assert "buyer@example.com" in text
        assert order.number in text
