# SPDX-FileCopyrightText: 2015-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""AutoDomeFlat in a Manager, over the bus, against core's fake instruments."""

import contextlib
import functools
import http.server
import json
import logging
import socket
import threading
import time

import numpy as np
import pytest
from astropy.config.paths import set_temp_cache
from astropy.io import fits
from chimera.controllers.imageserver.imageserver import ImageServer
from chimera.controllers.scheduler.handlers import AutoFlatHandler
from chimera.controllers.scheduler.model import AutoFlat
from chimera.core.bus import Bus
from chimera.core.exceptions import ProgramExecutionException
from chimera.core.manager import Manager
from chimera.core.site import Site
from chimera.instruments.fakecamera import FakeCamera
from chimera.instruments.fakedome import FakeDome
from chimera.instruments.fakefilterwheel import FakeFilterWheel
from chimera.instruments.fakelamp import FakeLamp
from chimera.instruments.faketelescope import FakeTelescope
from chimera.interfaces.telescope import TelescopePierSide
from chimera.util.image import Image

from chimera_domeflat.controllers.autodomeflat import AutoDomeFlat

FLAT_ALT, FLAT_AZ, DOME_AZ = 80.0, 120.0, 10.0
LAMP = "/FakeLamp/fake"
SETUP = {"R": [LAMP, 0.1], "B": [LAMP, 0.3]}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def manager():
    bus = Bus(f"tcp://127.0.0.1:{free_port()}")
    bus_thread = threading.Thread(target=bus.run_forever, daemon=True)
    bus_thread.start()
    assert bus._bus_started.wait(5)
    manager = Manager(bus, site=Site())
    yield manager
    manager.shutdown()
    bus.shutdown()
    bus_thread.join(timeout=10)


@pytest.fixture
def chimera_log(caplog):
    # chimera's logger does not propagate to the root logger caplog listens on
    logger = logging.getLogger("chimera")
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


@pytest.fixture
def setup_file(tmp_path):
    path = tmp_path / "domeflats.json"
    path.write_text(f"# filter: [lamp, exptime]\n{json.dumps(SETUP)}\n")
    return path


def start(manager, tmp_path, setup_file, **config):
    manager.add_class(
        ImageServer,
        "test",
        {"images_dir": str(tmp_path / "images"), "night_dir": "", "httpd": False},
    )
    manager.add_class(FakeTelescope, "fake")
    manager.add_class(
        FakeCamera, "fake", {"ccd_width": 32, "ccd_height": 32, "use_dss": False}
    )
    manager.add_class(FakeFilterWheel, "fake", {"filters": ["R", "B"]})
    manager.add_class(FakeDome, "fake", {"telescope": "/FakeTelescope/fake"})
    manager.add_class(FakeLamp, "fake")
    manager.add_class(
        AutoDomeFlat,
        "flats",
        {
            "telescope": "/FakeTelescope/fake",
            "camera": "/FakeCamera/fake",
            "filterwheel": "/FakeFilterWheel/fake",
            "dome": "/FakeDome/fake",
            "flat_alt": FLAT_ALT,
            "flat_az": FLAT_AZ,
            "dome_az": DOME_AZ,
            "config_file": str(setup_file),
        }
        | config,
    )
    return manager.get_proxy("/AutoDomeFlat/flats")


def frames(tmp_path):
    return sorted((tmp_path / "images").glob("domeflat-*.fits"))


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_flats_run_end_to_end_per_filter(
    manager, tmp_path, setup_file, chimera_log, monkeypatch
):
    opened, closed = [], []
    from_url = Image.from_url

    def recording_from_url(url, *args, **kwargs):
        image = from_url(url, *args, **kwargs)
        opened.append(image.filename)
        close = image.close
        image.close = lambda: (closed.append(image.filename), close())
        return image

    monkeypatch.setattr(Image, "from_url", staticmethod(recording_from_url))
    flats = start(manager, tmp_path, setup_file)
    events = []

    def expose_complete(filter_id, i_flat, exp_time, level):
        events.append((filter_id, i_flat, exp_time, level))

    flats.expose_complete += expose_complete
    try:
        assert flats.get_flats("R", 2) == 2
        assert flats.get_flats("B") == 1  # n_flats defaults to one
        assert wait_for(lambda: len(events) == 3), f"events: {events}"
    finally:
        flats.expose_complete -= expose_complete

    assert [(e[0], e[1], e[2]) for e in events] == [
        ("R", 0, 0.1),
        ("R", 1, 0.1),
        ("B", 0, 0.3),
    ]
    assert all(type(e[3]) is float and e[3] > 0 for e in events)
    # delivered locally either way, but a numpy scalar never reaches a remote bus
    assert "serialization issue" not in chimera_log.text

    # one camera exposure per flat, each at its filter's exposure time
    written = frames(tmp_path)
    assert [fits.getheader(f)["EXPTIME"] for f in written] == [0.1, 0.1, 0.3]
    assert all(fits.getheader(f)["IMAGETYP"] == "FLAT" for f in written)
    assert manager.get_proxy("/FakeFilterWheel/fake").get_filter() == "B"

    tel = manager.get_proxy("/FakeTelescope/fake")
    assert tel.get_alt() == pytest.approx(FLAT_ALT, abs=0.5)
    assert tel.get_az() == pytest.approx(FLAT_AZ, abs=0.5)
    assert not tel.is_tracking()
    assert manager.get_proxy("/FakeDome/fake").get_az() == pytest.approx(DOME_AZ)
    assert not manager.get_proxy(LAMP).is_switched_on()

    # every frame opened to measure it is closed again
    assert len(opened) == 3 and sorted(closed) == sorted(opened)


def test_the_scheduler_call_and_abort_stop_a_run(
    manager, tmp_path, setup_file, monkeypatch
):
    setup_file.write_text(json.dumps({"R": [LAMP, 1.0]}))
    flats = start(manager, tmp_path, setup_file)
    events = []
    flats.expose_complete += lambda *args: events.append(args)
    # what ProgramExecutor injects from the scheduler's "autoflat" location
    monkeypatch.setattr(AutoFlatHandler, "autoflat", flats, raising=False)
    action = AutoFlat(filter="R", frames=50)
    errors = []

    def process():
        try:
            AutoFlatHandler.process(action)
        except ProgramExecutionException as e:
            errors.append(e)

    worker = threading.Thread(target=process, daemon=True)
    worker.start()
    assert wait_for(lambda: events, timeout=20), "no flat before the abort"
    assert manager.get_proxy(LAMP).is_switched_on()

    # the scheduler can fork a duplicate program: it must not share the lamp
    with pytest.raises(Exception, match="already in progress"):
        flats.get_flats("R", 1)

    t0 = time.monotonic()
    AutoFlatHandler.abort(action)
    worker.join(timeout=10)
    assert not worker.is_alive(), "the run did not stop after abort()"
    assert time.monotonic() - t0 < 5

    # returning (not raising) is what the executor marks ABORTED, not ERROR
    assert errors == []
    assert 1 <= len(frames(tmp_path)) < 50
    assert not manager.get_proxy(LAMP).is_switched_on()


def test_the_lamp_is_switched_off_after_an_error(manager, tmp_path, setup_file):
    # the camera is not there: the first expose fails with the lamp on
    flats = start(manager, tmp_path, setup_file, camera="/FakeCamera/missing")
    lamp_was_on = threading.Event()
    done = threading.Event()

    def watch_lamp():
        lamp = manager.get_proxy(LAMP)
        while not done.is_set():
            if lamp.is_switched_on():
                lamp_was_on.set()
            time.sleep(0.05)

    watcher = threading.Thread(target=watch_lamp, daemon=True)
    watcher.start()
    try:
        with pytest.raises(Exception, match="FakeCamera/missing"):
            flats.get_flats("R", 2)
    finally:
        done.set()
        watcher.join(timeout=5)

    assert not manager.get_proxy(LAMP).is_switched_on(), "the lamp was left on"
    assert lamp_was_on.is_set(), "the run failed before the lamp was switched on"


def test_a_failed_slew_is_fatal(manager, tmp_path, setup_file, chimera_log):
    # FakeTelescope refuses an altitude below its horizon limit
    flats = start(manager, tmp_path, setup_file, flat_alt=-10)

    with pytest.raises(Exception, match="Could not slew to the flat position"):
        flats.get_flats("R", 2)

    assert frames(tmp_path) == []
    assert not manager.get_proxy(LAMP).is_switched_on()
    # pier_side is unset by default: nothing to warn about
    assert not [r for r in chimera_log.records if "pier" in r.getMessage().lower()]


def test_the_pier_side_is_set_before_the_slew(manager, tmp_path, setup_file):
    # the refused slew ends the run right after the pier side is set
    flats = start(manager, tmp_path, setup_file, pier_side="west", flat_alt=-10)

    with contextlib.suppress(Exception):
        flats.get_flats("R", 1)

    tel = manager.get_proxy("/FakeTelescope/fake")
    assert tel.get_pier_side() == TelescopePierSide.WEST


def test_the_setup_file_path_expands_home_and_names_missing_filters(
    manager, tmp_path, setup_file, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    flats = start(manager, tmp_path, setup_file, config_file="~/domeflats.json")

    with pytest.raises(Exception, match=r"filter V .*\(have: B, R\)"):
        flats.get_flats("V", 1)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def test_a_frame_on_an_image_server_is_measured_from_a_temporary_copy(
    manager, tmp_path, setup_file, monkeypatch
):
    served = tmp_path / "served"
    served.mkdir()
    fits.PrimaryHDU(np.full((8, 8), 1234.0, dtype=np.float32)).writeto(
        served / "flat.fits"
    )
    handler = functools.partial(QuietHandler, directory=str(served))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    start(manager, tmp_path, setup_file)
    flats = manager.resources.get("/AutoDomeFlat/flats").instance
    # what a camera on another machine returns: its own path, then the server's
    url = f"file:///elsewhere/flat.fits,http://127.0.0.1:{server.server_port}/flat.fits"

    try:
        with set_temp_cache(tmp_path / "astropy-cache"):
            level = flats._measure(url)
    finally:
        server.shutdown()
        server.server_close()

    assert level == 1234.0 and type(level) is float
    assert list(cwd.iterdir()) == []
