"""Phase-3 slice 3 — provider catalog probing that feeds the provision form's size/image/region pickers.

The null backend ships static DigitalOcean-shaped catalogs (so dry-run and the probe-failure fallback are
usable); a libcloud backend probes the live provider and labels each option. ``service.provider_catalog``
caches per provider and fails soft to the null catalog so the form never renders empty dropdowns.
"""

from __future__ import annotations

from registrar import service
from registrar.drivers import CatalogOption, LibcloudCompute, NullCompute

# --- null backend static catalogs ----------------------------------------------

def test_null_backend_catalogs_are_populated_and_shaped():
    n = NullCompute()
    for opts in (n.list_sizes(), n.list_images(), n.list_regions()):
        assert opts and all(isinstance(o, CatalogOption) and o.id and o.label for o in opts)
    assert any(o.id == "s-1vcpu-1gb" for o in n.list_sizes())


# --- libcloud probing + labels -------------------------------------------------

class _Size:
    def __init__(self, id, ram=None, disk=None, extra=None):
        self.id = id
        self.ram = ram
        self.disk = disk
        self.extra = extra or {}


class _Img:
    def __init__(self, id, name, type_=None):
        self.id = id
        self.name = name
        self.extra = {"type": type_} if type_ else {}


class _Loc:
    def __init__(self, id, name=None):
        self.id = id
        self.name = name


class _Driver:
    def __init__(self, *a, **k):
        pass

    def list_sizes(self):
        return [_Size("s-1vcpu-1gb", ram=1024, disk=25, extra={"vcpus": 1})]

    def list_locations(self):
        return [_Loc("nyc1", "New York 1"), _Loc("sfo3")]

    def list_images(self):
        return [_Img("ubuntu-22-04-x64", "Ubuntu 22.04", "distribution"),
                _Img("snap-123", "my snapshot", "snapshot")]


def _lc(monkeypatch):
    monkeypatch.setattr("registrar.drivers._LIBCLOUD_COMPUTE", True)
    monkeypatch.setattr("registrar.drivers._lc_compute_driver", lambda name: _Driver)
    monkeypatch.setattr("registrar.drivers._LC_Compute", type("P", (), {"DIGITAL_OCEAN": "DIGITAL_OCEAN"}))
    return LibcloudCompute("digitalocean")


def test_libcloud_list_sizes_builds_a_human_label(monkeypatch):
    sizes = _lc(monkeypatch).list_sizes()
    assert sizes[0].id == "s-1vcpu-1gb"
    assert "1 vCPU" in sizes[0].label and "1 GB RAM" in sizes[0].label and "25 GB disk" in sizes[0].label


def test_libcloud_list_images_keeps_only_distributions_on_do(monkeypatch):
    imgs = _lc(monkeypatch).list_images()
    assert [i.id for i in imgs] == ["ubuntu-22-04-x64"]  # the snapshot is filtered out


def test_libcloud_list_regions_labels_with_name_when_present(monkeypatch):
    regions = {r.id: r.label for r in _lc(monkeypatch).list_regions()}
    assert regions["nyc1"] == "New York 1 (nyc1)"
    assert regions["sfo3"] == "sfo3"  # no name -> bare id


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
