# SPDX-FileCopyrightText: 2016-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""Controller that takes automated dome flats with a calibration lamp."""

import json
import os
import re
import tempfile
import threading

import numpy as np
from astropy.io import fits
from chimera.controllers.imageserver.imagerequest import ImageRequest
from chimera.core.chimeraobject import ChimeraObject
from chimera.core.constants import SYSTEM_CONFIG_DIRECTORY
from chimera.core.exceptions import ChimeraException
from chimera.interfaces.autoflat import IAutoFlat
from chimera.interfaces.camera import Shutter
from chimera.interfaces.telescope import TelescopePierSide
from chimera.util.image import Image, ImageUtil


class DomeFlatRunningException(ChimeraException):
    """
    Raised when get_flats is called while another run is in progress.
    """


def read_config_file(filename):
    """``{filter: [lamp_location, exptime]}`` from JSON; ``#`` starts a comment."""
    # module level: MetaObject wraps public class callables as bound methods
    with open(os.path.expanduser(filename)) as f:
        return json.loads(re.sub("#(.*)", "", f.read()))


class AutoDomeFlat(ChimeraObject, IAutoFlat):
    __config__ = {
        "flat_alt": 89,  # Domeflat telescope position - Altitude. (degrees)
        "flat_az": 78,  # Domeflat telescope position - Azimuth. (degrees)
        "dome_az": 90,  # Domeflat dome position - Azimuth. (degrees)
        # "EAST", "WEST", or None to leave the pier side to the telescope
        "pier_side": None,
        # {filter: [lamp_location, exptime]}: one fixed exposure time per filter
        "config_file": f"{SYSTEM_CONFIG_DIRECTORY}/domeflats.json",
    }

    def __init__(self):
        ChimeraObject.__init__(self)

        self._abort = threading.Event()
        self._abort.clear()
        # one set at a time: a second run would switch the lamp off under the first
        self._run_lock = threading.Lock()

    def _get_tel(self):
        return self.get_proxy(self["telescope"])

    def _get_dome(self):
        return self.get_proxy(self["dome"])

    def _get_cam(self):
        return self.get_proxy(self["camera"])

    def _get_filter_wheel(self):
        return self.get_proxy(self["filterwheel"])

    def _get_lamp(self, lamp):
        return self.get_proxy(str(lamp))

    def _lamp_and_exptime(self, filter_id):
        config = read_config_file(self["config_file"])
        if filter_id not in config:
            raise ChimeraException(
                f"No dome flat setup for filter {filter_id} in "
                f"{self['config_file']} (have: {', '.join(sorted(config))})"
            )
        lamp, exptime = config[filter_id]
        return str(lamp), float(exptime)

    def _set_filter(self, filter_id):
        if self["filterwheel"] is not None:
            self._get_filter_wheel().set_filter(filter_id)

    def _take_image(self, exptime, request=None):
        """The frame's URL, or None when aborted."""
        imrequest = ImageRequest(
            exptime=exptime,
            frames=1,
            shutter=Shutter.OPEN,
            filename=os.path.basename(ImageUtil.make_filename("domeflat-$DATE-$TIME")),
            type="FLAT",
        )
        if request is not None:
            imrequest.update(request)

        self.log.debug(f"Start frame. ImageRequest: {imrequest}")
        frames = self._get_cam().expose(imrequest)
        self.log.debug("End frame")

        if self._abort.is_set():
            return None

        if not frames:
            raise ChimeraException("Could not take an image")
        return frames[0]

    def _measure(self, url):
        """Flat level of the frame at url, fetched from its image server if remote."""
        image = Image.from_url(url)
        if image is None:
            raise ChimeraException(f"Could not open the image at {url}")
        try:
            if os.path.exists(image.filename):
                return self.get_flat_level(image.filename, image)
            # a temporary copy: download() would write it into the working directory
            with tempfile.TemporaryDirectory(prefix="domeflat-") as tmp:
                local = os.path.join(tmp, os.path.basename(image.filename))
                self.log.debug(f"Downloading {image.http()} to {local}")
                if not ImageUtil.download(image, local):
                    raise ChimeraException(
                        f"Error downloading image {image.filename} from {image.http()}"
                    )
                return self.get_flat_level(local, image)
        finally:
            image.close()

    def _move_scope(self):
        """Point at the flat screen. A failed slew is fatal."""
        tel = self._get_tel()

        if self["pier_side"]:
            if tel.features("TelescopePier"):
                side = TelescopePierSide(str(self["pier_side"]).upper())
                self.log.debug(f"Setting telescope pier side to {side}.")
                tel.set_pier_side(side)
            else:
                self.log.warning("Telescope does not support pier side.")

        alt, az = float(self["flat_alt"]), float(self["flat_az"])
        self.log.debug(f"Slewing scope to alt {alt} az {az}")
        try:
            tel.slew_to_alt_az(alt, az)
        except Exception as e:
            raise ChimeraException(
                f"Could not slew to the flat position (alt {alt} az {az}): {e}"
            ) from e

        try:
            if tel.is_tracking():
                tel.stop_tracking()
        except Exception:
            self.log.exception("Error stopping telescope tracking")

    def _move_dome(self):
        if self["dome"] is None:
            return
        dome = self._get_dome()
        # a tracking dome would follow the telescope off the screen
        dome.stand()
        dome.slew_to_az(float(self["dome_az"]))

    def _switch_lamp_on(self, lamp):
        self._get_lamp(lamp).switch_on()

    def _switch_lamp_off(self, lamp):
        self._get_lamp(lamp).switch_off()

    def get_flats(self, filter_id, n_flats=1, request=None):
        """
        Take flats on filter_id filter.

        :param filter_id: Filter name to take the Flats
        :param n_flats: Number of flats to take.
        :param request: Additional keywords to pass to ImageRequest.
        :return: Number of flats taken; fewer than n_flats after abort().
        """
        if not self._run_lock.acquire(blocking=False):
            raise DomeFlatRunningException(
                "A dome flat run is already in progress on this controller."
            )
        try:
            self._abort.clear()
            return self._get_flats(filter_id, n_flats, request)
        finally:
            self._run_lock.release()

    def _get_flats(self, filter_id, n_flats, request):
        lamp, exptime = self._lamp_and_exptime(filter_id)
        n_flats = 1 if n_flats is None else int(n_flats)

        self._set_filter(filter_id)
        self._move_dome()
        self._move_scope()

        taken = 0
        # an abort returns instead of raising: the scheduler reads that as ABORTED
        if self._abort.is_set():
            self.log.warning("Aborted before the lamp was switched on.")
            return taken

        try:
            self._switch_lamp_on(lamp)
            while taken < n_flats and not self._abort.is_set():
                url = self._take_image(exptime, request)
                if url is None:
                    break
                flat_level = self._measure(url)

                self.expose_complete(filter_id, taken, exptime, flat_level)
                self.log.debug(f"Done taking image, average counts = {flat_level:f}.")
                taken += 1
        finally:
            self._switch_lamp_off(lamp)

        if self._abort.is_set():
            self.log.warning(f"Aborted after {taken} of {n_flats} flats.")
        return taken

    def get_flat_level(self, filename, image):
        """
        Returns average counts from image
        """
        # plain float: msgspec cannot encode a numpy scalar in expose_complete
        return float(np.mean(fits.getdata(filename)))

    def abort(self):
        """Stop the running set; the lamp is switched off on the way out."""
        self._abort.set()
        try:
            self._get_cam().abort_exposure()
        except Exception:
            self.log.exception("Error aborting the current exposure")
