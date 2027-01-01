"""Phase-3 slice 3 — provider catalog probing that feeds the provision form's size/image/region pickers.

The null backend ships static DigitalOcean-shaped catalogs (so dry-run and the probe-failure fallback are
usable); a libcloud backend probes the live provider and labels each option. ``service.provider_catalog``
caches per provider and fails soft to the null catalog so the form never renders empty dropdowns.
"""

from __future__ import annotations

from types import SimpleNamespace

from registrar import service
from registrar.drivers import CatalogOption, LibcloudCompute, NullCompute, _region_label

# --- null backend static catalogs ----------------------------------------------

def test_null_backend_catalogs_are_populated_and_shaped():
    n = NullCompute()
    for opts in (n.list_sizes(), n.list_images(), n.list_regions()):
        assert opts and all(isinstance(o, CatalogOption) and o.id and o.label for o in opts)
    assert any(o.id == "s-1vcpu-1gb" for o in n.list_sizes())


# --- libcloud probing + labels -------------------------------------------------

def _do():
    return LibcloudCompute("digitalocean", secrets={"digitalocean_key": "tok"})


def test_digitalocean_sizes_show_cpu_memory_disk_and_price(do_api):
    size = _do().list_sizes()[0]
    assert size.id == "s-1vcpu-1gb"
    assert size.label == "s-1vcpu-1gb — 1 vCPU / 1 GB RAM / 25 GB disk / $6/month"


def test_digitalocean_images_are_distributions_named_and_grouped(do_api):
    """The id is the slug, because that is what the default-image setting holds. DigitalOcean leaves the
    distribution out of the name. The account's snapshot is not offered."""
    assert [(i.id, i.label, i.group) for i in _do().list_images()] == [
        ("debian-12-x64", "Debian 12 x64", "Debian"),
        ("ubuntu-22-04-x64", "Ubuntu 22.04 (LTS) x64", "Ubuntu"),
        ("ubuntu-24-04-x64", "Ubuntu 24.04 (LTS) x64", "Ubuntu"),
    ]


def test_digitalocean_regions_are_labelled_with_their_name(do_api):
    assert [(r.id, r.label) for r in _do().list_regions()] == [("nyc1", "New York 1 (nyc1)")]


def test_region_without_a_name_shows_its_id():
    assert _region_label(SimpleNamespace(id="sfo3", name=None)) == "sfo3"


# --- provider_catalog cache + fail-soft ----------------------------------------

def test_provider_catalog_null_returns_all_axes():
    service._catalog_cache.clear()
    cat = service.provider_catalog("null")
    assert set(cat) == {"sizes", "images", "regions"}
    assert all(cat.values())
    assert all("id" in o and "label" in o for o in cat["sizes"])


def test_provider_catalog_caches_by_provider(monkeypatch):
    service._catalog_cache.clear()
    calls = {"n": 0}
    real = service.get_compute

    def counting(provider="null", secrets=None):
        calls["n"] += 1
        return real(provider, secrets=secrets)

    monkeypatch.setattr(service, "get_compute", counting)
    service.provider_catalog("null")
    service.provider_catalog("null")
    assert calls["n"] == 1  # second call served from cache, not re-probed


def test_provider_catalog_fails_soft_to_null_on_probe_error(monkeypatch):
    service._catalog_cache.clear()

    def boom(provider="null", secrets=None):
        raise RuntimeError("bad token")

    monkeypatch.setattr(service, "get_compute", boom)
    cat = service.provider_catalog("digitalocean")
    assert cat["sizes"] and any(o["id"] == "s-1vcpu-1gb" for o in cat["sizes"])  # null fallback served
