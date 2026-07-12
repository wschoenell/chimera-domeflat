# SPDX-FileCopyrightText: 2016-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""Controller that takes automated dome flats with a calibration lamp."""

import json
import os
import re
import threading
import time

import numpy as np
from astropy.io import fits
from chimera.controllers.imageserver.imagerequest import ImageRequest
from chimera.core.chimeraobject import ChimeraObject
from chimera.core.constants import SYSTEM_CONFIG_DIRECTORY
from chimera.core.exceptions import ChimeraException, ProgramExecutionAborted
from chimera.interfaces.autoflat import IAutoFlat
from chimera.interfaces.camera import Shutter
from chimera.interfaces.telescope import TelescopePier
from chimera.util.image import Image, ImageUtil


class AutoDomeFlat(ChimeraObject, IAutoFlat):
    __config__ = {
        "flat_alt": 89,  # Domeflat telescope position - Altitude. (degrees)
        "flat_az": 78,  # Domeflat telescope position - Azimuth. (degrees)
        "dome_az": 90,  # Domeflat dome position - Azimuth. (degrees)
        "pier_side": None,  # Pier side to take the dome flat
        "exptime_increment": 0.2,  # Exposure time increment on integration. (seconds)
        "exptime_max": 300,  # Maximum exposure time. (seconds)
        "idealCounts": 25000,  # Ideal flat CCD counts.
        "config_file": f"{SYSTEM_CONFIG_DIRECTORY}/domeflats.json",
    }

    def __init__(self):
        ChimeraObject.__init__(self)

        self._abort = threading.Event()
        self._abort.clear()

    def _get_site(self):
        return self.get_proxy(self["site"])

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

    def _take_image(self, exptime, filter, download=False):
        cam = self._get_cam()
        if self["filterwheel"] is not None:
            fw = self._get_filter_wheel()
            fw.set_filter(filter)
        self.log.debug("Start frame")
        request = ImageRequest(
            exptime=exptime,
            frames=1,
            shutter=Shutter.OPEN,
            filename=os.path.basename(ImageUtil.make_filename("domeflat-$DATE-$TIME")),
            type="FLAT",
        )
        self.log.debug(f"ImageRequest: {request}")
        frames = cam.expose(request)
        self.log.debug("End frame")

        # checking for aborting signal
        if self._abort.is_set():
            self.log.warning("Aborting exposure!")
            raise ProgramExecutionAborted()

        if frames:
            image = Image.from_url(frames[0])
            # If image is on a remote server, download it.
            if download and not os.path.exists(image.filename):
                t0 = time.time()
                self.log.debug(f"Downloading image from server to {image.filename}")
                if not ImageUtil.download(image):
                    raise ChimeraException(
                        f"Error downloading image {image.filename} from {image.http()}"
                    )
                self.log.debug(
                    f"Finished download. Took {time.time() - t0:3.2f} seconds"
                )
            return image.filename, image
        else:
            raise Exception("Could not take an image")

    def _move_scope(self, pier_side=None):
        """
        Moves the scope, usually to zenith
        """
        tel = self._get_tel()

        if pier_side is not None and tel.features(TelescopePier):
            self.log.debug(
                f"Setting telescope pier side to {str(tel.get_pier_side()).lower()}."
            )
            tel.set_side_of_pier(self["pier_side"])
        else:
            self.log.warning("Telescope does not support pier side.")

        try:
            self.log.debug(
                f"Slewing scope to alt {self['flat_alt']} az {self['flat_az']}"
            )

            tel.slew_to_alt_az(self["flat_alt"], self["flat_az"])
            if tel.is_tracking():
                tel.stop_tracking()

        except Exception:
            self.log.exception("Error moving the telescope")

    def _move_dome(self):
        dome = self._get_dome()

        dome.stand()

        dome.slew_to_az(self["dome_az"])

    def _switch_lamp_on(self, lamp):
        self._get_lamp(lamp).switch_on()

    def _switch_lamp_off(self, lamp):
        self._get_lamp(lamp).switch_off()

    def get_flats(self, filter_id, n_flats=None):
        """
        Take flats on filter_id filter.

        :param filter_id: Filter name to take the Flats
        :param n_flats: Number of flats to take.
        """

        # Read fresh coefficients from file.
        lamp, exptime = self.read_config_file(self["config_file"])[filter_id]

        self._abort.clear()

        self._move_dome()

        self._move_scope(pier_side=self["pier_side"])

        self._switch_lamp_on(lamp)

        for i_flat in range(n_flats):
            filename, image = self._take_image(
                exptime=exptime, filter=filter_id, download=True
            )

            flat_level = self.get_flat_level(filename, image)

            self.expose_complete(filter_id, i_flat, exptime, flat_level)
            self.log.debug(f"Done taking image, average counts = {flat_level:f}.")

            # checking for aborting signal
            if self._abort.is_set():
                self.log.warning("Aborting!")
                self._get_tel().stop_tracking()
                return

        self._switch_lamp_off(lamp)

    def get_flat_level(self, filename, image):
        """
        Returns average counts from image
        """

        frame = fits.getdata(filename)
        img_mean = np.mean(frame)
        return img_mean

    @staticmethod
    def read_config_file(filename):
        with open(filename) as f:
            config = json.loads(re.sub("#(.*)", "", f.read()))
        return config
