# camwall: GStreamer webrtcsink + VA-API (Intel Quick Sync) camera wall.
#
# Base: Alpine 3.23 = GStreamer 1.26.9, gst-plugins-rs 0.14.3 (webrtcsink,
# rtpgccbwe, gst-webrtc-signalling-server), Python 3.12. Debian/Ubuntu do not
# package gst-plugins-rs' webrtc plugin.
#
# NOT Alpine 3.24 (GStreamer 1.28): its gst-plugins-bad has no webrtcbin
# (/usr/lib/gstreamer-1.0/libgstwebrtc.so is missing from the package), because
# GStreamer 1.28 needs libnice >= 0.1.23 and Alpine still ships 0.1.22, so
# meson silently skips the webrtc plugin. webrtcsink cannot work without
# webrtcbin. Move to a newer Alpine only once `apk info -L gst-plugins-bad`
# lists libgstwebrtc.so again; the build-time selftest below fails otherwise.
FROM alpine:3.23

RUN apk add --no-cache \
        python3 \
        py3-gobject3 \
        py3-paho-mqtt \
        gstreamer \
        gstreamer-tools \
        gst-plugins-base \
        gst-plugins-good \
        gst-plugins-bad \
        gst-plugins-ugly \
        gst-libav \
        gst-plugins-rs-rswebrtc \
        gst-plugins-rs-rsrtp \
        gst-plugins-rs-tools \
        libnice-gstreamer \
        intel-media-driver \
        libva-utils \
        py3-pip \
        py3-aiohttp \
        py3-cryptography \
        py3-protobuf \
        py3-websockets \
        py3-oauthlib \
    && adduser -D -h /home/camwall -u 1000 camwall

#  python3 / py3-gobject3     Python + PyGObject (Gst/GstVideo/GstSdp typelibs come with
#                             gstreamer / gst-plugins-base, GstWebRTC with gst-plugins-bad)
#  py3-paho-mqtt              Home Assistant MQTT link (web) and ring-mqtt discovery (streamer)
#  gst-plugins-good           rtspsrc, RTP depayloaders/payloaders, rtpbin, FEC/RTX
#  gst-plugins-bad            webrtcbin, h264parse/h265parse, dtls, srtp, sctp and the VA
#                             plugin (vah264dec, vah265dec, vapostproc, vah264lpenc)
#  gst-plugins-ugly           x264enc (encoder mode "software")
#  gst-libav                  avdec_h264/avdec_h265 (encoder mode "software")
#  gst-plugins-rs-*           webrtcsink/webrtcsrc, rtpgccbwe, gst-webrtc-signalling-server
#  libnice-gstreamer          ICE (nicesrc/nicesink) for webrtcbin
#  intel-media-driver         the iHD VA-API driver for Intel Gen8+ GPUs
#  libva-utils                vainfo, for troubleshooting
#  py3-pip + py3-aiohttp, -cryptography, -protobuf, -websockets, -oauthlib
#                             compiled dependencies of ring-doorbell (direct Ring
#                             sign-in), so pip needs no compiler

# Ring sign-in library (python-ring-doorbell) is not packaged for Alpine: a
# venv that also sees the Alpine packages above (gi, paho, aiohttp, ...), so
# pip only adds the pure-Python rest. PATH makes "python3" the venv's.
COPY streamer/requirements-ring.txt /tmp/requirements-ring.txt
RUN python3 -m venv --system-site-packages --without-pip /opt/venv \
    && python3 -m pip --python /opt/venv/bin/python3 install --no-cache-dir --no-compile \
           -r /tmp/requirements-ring.txt \
    && /opt/venv/bin/python3 -c "import ring_doorbell, gi; print('ring_doorbell', ring_doorbell.__version__)" \
    && rm /tmp/requirements-ring.txt
ENV PATH=/opt/venv/bin:$PATH

ENV LIBVA_DRIVER_NAME=iHD \
    XDG_CACHE_HOME=/tmp/cache \
    GST_DEBUG=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CAMWALL_CONFIG=/config/config.toml \
    CAMWALL_DATA=/data

WORKDIR /app
COPY entrypoint.py camwall_config.py /app/
COPY streamer/ /app/streamer/
COPY web/ /app/web/

# Usable without any mounted config: /config/config.toml is optional (the
# CAMWALL_ADMIN_PASSWORD etc. environment variables replace it) and /data is
# created here, so a container started without volumes still runs (its data
# is then lost with the container; mount /data to keep it).
RUN mkdir -p /config /data && chown camwall:camwall /data

# Fail the build (instead of the first `docker compose up`) when an element,
# property, signal or typelib camwall needs is missing. No GPU at build time:
# the hardware checks and the WebRTC loopback run with
#   docker compose exec camwall python3 /app/streamer/streamer.py --selftest
RUN GST_REGISTRY=/tmp/build-registry.bin CAMWALL_DATA=/tmp/selftest-data \
        python3 /app/streamer/streamer.py --config /dev/null --selftest --no-gpu \
    && rm -rf /tmp/build-registry.bin /tmp/selftest-data /tmp/cache

# Runs as root only to fix /data ownership and GPU group access, then starts
# the services as user 'camwall' (see entrypoint.py).
CMD ["python3", "/app/entrypoint.py"]
