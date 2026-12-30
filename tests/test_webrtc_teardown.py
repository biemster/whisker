import asyncio
import io
import os
import sys
import threading
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import whisker.webrtc_manager as wm


class FakeClosedTransport:
    def __init__(self, closing=True, sock=None, loop=None):
        self._closing = closing
        self._sock = sock
        self._loop = loop

    def is_closing(self):
        return self._closing

    def sendto(self, data, addr):
        if self._sock is None:
            try:
                self._sock.sendto(data, addr)
            except Exception as exc:
                self._loop.call_exception_handler({"exception": exc})


class InvalidStateError(Exception):
    pass


class FakeRTCPeerConnection:
    def __init__(self, configuration=None):
        self._handlers = {}
        self.remoteDescription = None
        self.localDescription = None
        self.iceConnectionState = "checking"
        self.connectionState = "connecting"
        self.closed = False
        self._connect_task = None
        self.added_tracks = []
        self.added_transceivers = []
        self.transceivers = []
        self.added_ice_candidates = []

    def on(self, event_name):
        def decorator(fn):
            self._handlers.setdefault(event_name, []).append(fn)
            return fn
        return decorator

    def addTrack(self, track):
        self.added_tracks.append(track)

    def addTransceiver(self, kind, direction="sendrecv"):
        t = types.SimpleNamespace(kind=kind, direction=direction)
        self.added_transceivers.append(t)
        self.transceivers.append(t)
        return t

    def getTransceivers(self):
        return self.transceivers

    async def setRemoteDescription(self, desc):
        self.remoteDescription = desc
        if getattr(desc, "type", None) == "offer" or (isinstance(desc, tuple) and len(desc) >= 2 and desc[1] == "offer"):
            if not self.transceivers:
                self.transceivers = [
                    types.SimpleNamespace(kind="audio", direction="sendrecv"),
                    types.SimpleNamespace(kind="video", direction="sendrecv"),
                ]
        # Yield briefly so a concurrent hangup can race mid-negotiation in test
        await asyncio.sleep(0.02)

    async def createOffer(self):
        return types.SimpleNamespace(sdp="v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=recvonly\r\nm=audio 9 UDP/TLS/RTP/SAVPF 0\r\na=recvonly\r\n", type="offer")

    async def createAnswer(self):
        return types.SimpleNamespace(sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 0\r\n", type="answer")

    async def setLocalDescription(self, desc):
        self.localDescription = desc
        # Simulate aiortc's internal unawaited RTCPeerConnection.__connect() task
        loop = asyncio.get_running_loop()

        async def _fake_connect():
            await asyncio.sleep(0.03)
            if self.closed:
                raise InvalidStateError("RTCIceTransport is closed")

        self._connect_task = loop.create_task(_fake_connect())

        # Simulate aioice's Transaction.__retry() timer firing right after transport closes
        def _fake_retry():
            proto = FakeStunProtocol(FakeClosedTransport(closing=True, sock=None, loop=None))
            proto.send_stun(b"stun", ("1.2.3.4", 1234))

        loop.call_later(0.02, _fake_retry)

    async def addIceCandidate(self, cand):
        self.added_ice_candidates.append(cand)

    async def close(self):
        self.closed = True
        self.iceConnectionState = "closed"
        self.connectionState = "closed"


class FakeStunProtocol:
    def __init__(self, transport):
        self.transport = transport

    def send_stun(self, message, addr):
        self.transport.sendto(bytes(message), addr)


class TestWebRTCTeardown(unittest.TestCase):
    def test_aioice_safe_send_stun_patch_prevents_attribute_error(self):
        fake_aioice = types.ModuleType("aioice")
        fake_aioice_ice = types.ModuleType("aioice.ice")
        fake_aioice_ice.StunProtocol = FakeStunProtocol
        fake_aioice.ice = fake_aioice_ice

        with patch.dict(sys.modules, {"aioice": fake_aioice, "aioice.ice": fake_aioice_ice}), \
             patch.object(wm, "AIORTC_AVAILABLE", True):
            wm._install_aioice_safe_shutdown_patch()
            proto = FakeStunProtocol(FakeClosedTransport(closing=True, sock=None, loop=None))
            # Must return silently without AttributeError
            proto.send_stun(b"hello", ("127.0.0.1", 5000))

    def test_run_incoming_call_rapid_hangup_no_unretrieved_task_or_timer_errors(self):
        stderr_capture = io.StringIO()
        posts = []

        class DummyGui:
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                pass
            def close(self):
                pass

        sess = wm.WhiskerWebRTCSession(
            server_url="http://127.0.0.1:9999",
            client_uuid="u1",
            client_token="t1",
            client_name="backup",
            host_uuid="h1",
            host_name="b100",
            call_id="call_test_1"
        )
        sess._post_json = lambda ep, payload: posts.append((ep, payload)) or {"status": "ok"}

        call_loop = asyncio.new_event_loop()
        sess.loop = call_loop
        sess._using_lifecycle_runner = True
        call_loop.set_exception_handler(sess._asyncio_exception_handler)

        def runner():
            asyncio.set_event_loop(call_loop)
            try:
                call_loop.run_until_complete(
                    sess.run_incoming_call(
                        offer_sdp="v=0\r\na=mid:0\r\n",
                        peer_name="b100",
                        is_video=True,
                        call_id="call_test_1"
                    )
                )
            finally:
                if not call_loop.is_closed():
                    call_loop.close()

        fake_aioice = types.ModuleType("aioice")
        fake_aioice_ice = types.ModuleType("aioice.ice")
        fake_aioice_ice.StunProtocol = FakeStunProtocol
        fake_aioice.ice = fake_aioice_ice

        with patch.dict(sys.modules, {"aioice": fake_aioice, "aioice.ice": fake_aioice_ice}), \
             patch.object(wm, "AIORTC_AVAILABLE", True), \
             patch.object(wm, "RTCPeerConnection", FakeRTCPeerConnection), \
             patch.object(wm, "RTCSessionDescription", lambda sdp, type: (sdp, type)), \
             patch.object(wm, "RTCConfiguration", lambda iceServers: iceServers), \
             patch.object(wm, "RTCIceServer", lambda urls: urls), \
             patch.object(wm, "CallGui", DummyGui), \
             patch.object(sys, "stderr", stderr_capture):
            wm._install_aioice_safe_shutdown_patch()

            t = threading.Thread(target=runner, daemon=True)
            t.start()
            # Trigger remote hangup right after accept/connect starts
            threading.Event().wait(0.03)
            sess.hangup(notify_server=False)
            t.join(timeout=3.0)

        self.assertFalse(t.is_alive(), "Incoming call thread did not exit cleanly after hangup")
        self.assertTrue(call_loop.is_closed(), "Call event loop was not closed")
        self.assertTrue(sess._cleanup_done, "Session cleanup did not finish")
        err_text = stderr_capture.getvalue()
        self.assertNotIn("Task exception was never retrieved", err_text)
        self.assertNotIn("AttributeError", err_text)
        self.assertNotIn("InvalidStateError", err_text)

    def test_hangup_before_answer_sent_aborts_signaling(self):
        posts = []

        class DummyGui:
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                pass
            def close(self):
                pass

        sess = wm.WhiskerWebRTCSession(
            server_url="http://127.0.0.1:9999",
            client_uuid="u1",
            client_token="t1",
            client_name="backup",
            host_uuid="h1",
            host_name="b100",
            call_id="call_test_2"
        )
        sess._post_json = lambda ep, payload: posts.append((ep, payload)) or {"status": "ok"}

        call_loop = asyncio.new_event_loop()
        sess.loop = call_loop
        sess._using_lifecycle_runner = True
        call_loop.set_exception_handler(sess._asyncio_exception_handler)

        def runner():
            asyncio.set_event_loop(call_loop)
            try:
                call_loop.run_until_complete(
                    sess.run_incoming_call(
                        offer_sdp="v=0\r\na=mid:0\r\n",
                        peer_name="b100",
                        is_video=True,
                        call_id="call_test_2"
                    )
                )
            finally:
                if not call_loop.is_closed():
                    call_loop.close()

        with patch.object(wm, "AIORTC_AVAILABLE", True), \
             patch.object(wm, "RTCPeerConnection", FakeRTCPeerConnection), \
             patch.object(wm, "RTCSessionDescription", lambda sdp, type: (sdp, type)), \
             patch.object(wm, "RTCConfiguration", lambda iceServers: iceServers), \
             patch.object(wm, "RTCIceServer", lambda urls: urls), \
             patch.object(wm, "CallGui", DummyGui):
            t = threading.Thread(target=runner, daemon=True)
            t.start()
            # Hangup while setRemoteDescription is awaiting (0.02s)
            threading.Event().wait(0.005)
            sess.hangup(notify_server=False)
            t.join(timeout=3.0)

        self.assertFalse(t.is_alive())
        self.assertTrue(call_loop.is_closed())
        self.assertEqual(posts, [], "Answer must not be sent if call hung up mid-negotiation")

    def test_outgoing_call_without_sources_uses_recvonly_no_fake_tracks(self):
        posts = []

        class DummyGui:
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                pass
            def close(self):
                pass

        sess = wm.WhiskerWebRTCSession(
            server_url="http://127.0.0.1:9999",
            client_uuid="u1",
            client_token="t1",
            client_name="cli",
            host_uuid="h1",
            host_name="phone",
            call_id="call_recvonly_out"
        )
        sess._post_json = lambda ep, payload: posts.append((ep, payload)) or {"status": "ok", "call_id": "call_recvonly_out"}

        loop = asyncio.new_event_loop()
        try:
            with patch.object(wm, "AIORTC_AVAILABLE", True), \
                 patch.object(wm, "RTCPeerConnection", FakeRTCPeerConnection), \
                 patch.object(wm, "RTCSessionDescription", lambda sdp, type: (sdp, type)), \
                 patch.object(wm, "RTCConfiguration", lambda iceServers: iceServers), \
                 patch.object(wm, "RTCIceServer", lambda urls: urls), \
                 patch.object(wm, "CallGui", DummyGui):
                self.assertFalse(sess._offer_sent)
                ok = loop.run_until_complete(sess.start_outgoing_call(video_source=None, audio_source=None))
                self.assertTrue(ok)
                self.assertTrue(sess._offer_sent)
                self.assertEqual(sess.pc.added_tracks, [])
                self.assertEqual(
                    [(t.kind, t.direction) for t in sess.pc.added_transceivers],
                    [("video", "recvonly"), ("audio", "recvonly")]
                )
                loop.run_until_complete(sess.async_cleanup())
        finally:
            if not loop.is_closed():
                loop.close()

    def test_incoming_call_without_sources_sets_recvonly_no_fake_tracks(self):
        posts = []

        class DummyGui:
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                pass
            def close(self):
                pass

        sess = wm.WhiskerWebRTCSession(
            server_url="http://127.0.0.1:9999",
            client_uuid="u1",
            client_token="t1",
            client_name="cli",
            host_uuid="h1",
            host_name="phone",
            call_id="call_recvonly_in"
        )
        sess._post_json = lambda ep, payload: posts.append((ep, payload)) or {"status": "ok"}

        loop = asyncio.new_event_loop()
        try:
            with patch.object(wm, "AIORTC_AVAILABLE", True), \
                 patch.object(wm, "RTCPeerConnection", FakeRTCPeerConnection), \
                 patch.object(wm, "RTCSessionDescription", lambda sdp, type: (sdp, type)), \
                 patch.object(wm, "RTCConfiguration", lambda iceServers: iceServers), \
                 patch.object(wm, "RTCIceServer", lambda urls: urls), \
                 patch.object(wm, "CallGui", DummyGui):
                ok = loop.run_until_complete(
                    sess.accept_incoming_call(
                        offer_sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n",
                        peer_name="phone",
                        is_video=True,
                        video_source=None,
                        audio_source=None,
                        call_id="call_recvonly_in"
                    )
                )
                self.assertTrue(ok)
                self.assertEqual(sess.pc.added_tracks, [])
                self.assertEqual(
                    [(t.kind, t.direction) for t in sess.pc.transceivers],
                    [("audio", "recvonly"), ("video", "recvonly")]
                )
                self.assertEqual(len(posts), 1)
                self.assertEqual(posts[0][1]["type"], "webrtc_call_answer")
                loop.run_until_complete(sess.async_cleanup())
        finally:
            if not loop.is_closed():
                loop.close()

    def test_missing_media_sources_return_none_instead_of_fake_streams(self):
        with patch.object(wm, "AIORTC_AVAILABLE", True):
            self.assertIsNone(wm.create_video_source_track("/nonexistent/whisker_video_source.mp4"))
            self.assertIsNone(wm.create_audio_source_track("/nonexistent/whisker_audio_source.wav"))

    def test_early_ice_candidates_queued_before_is_active_and_flushed(self):
        posts = []

        class DummyGui:
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                pass
            def close(self):
                pass

        sess = wm.WhiskerWebRTCSession(
            server_url="http://127.0.0.1:9999",
            client_uuid="u1",
            client_token="t1",
            client_name="cli",
            host_uuid="h1",
            host_name="phone",
            call_id="call_early_ice"
        )
        sess._post_json = lambda ep, payload: posts.append((ep, payload)) or {"status": "ok"}

        # Candidate arrives before call_thread sets is_active = True
        self.assertFalse(sess.is_active)
        sess.submit_ice_candidate({
            "candidate": "candidate:1 1 udp 2122260223 192.168.1.5 54321 typ host",
            "sdpMid": "0",
            "sdpMLineIndex": 0
        })
        self.assertEqual(len(sess._raw_pending_candidates), 1)

        fake_sdp_mod = types.ModuleType("aiortc.sdp")
        fake_sdp_mod.candidate_from_sdp = lambda s: types.SimpleNamespace(raw=s, sdpMid=None, sdpMLineIndex=None)

        loop = asyncio.new_event_loop()
        try:
            with patch.dict(sys.modules, {"aiortc.sdp": fake_sdp_mod}), \
                 patch.object(wm, "AIORTC_AVAILABLE", True), \
                 patch.object(wm, "RTCPeerConnection", FakeRTCPeerConnection), \
                 patch.object(wm, "RTCSessionDescription", lambda sdp, type: (sdp, type)), \
                 patch.object(wm, "RTCConfiguration", lambda iceServers: iceServers), \
                 patch.object(wm, "RTCIceServer", lambda urls: urls), \
                 patch.object(wm, "CallGui", DummyGui):
                ok = loop.run_until_complete(
                    sess.accept_incoming_call(
                        offer_sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n",
                        peer_name="phone",
                        is_video=True,
                        call_id="call_early_ice"
                    )
                )
                self.assertTrue(ok)
                self.assertEqual(len(sess._raw_pending_candidates), 0)
                self.assertEqual(len(sess.pc.added_ice_candidates), 1)
                self.assertEqual(sess.pc.added_ice_candidates[0].sdpMid, "0")
                loop.run_until_complete(sess.async_cleanup())
        finally:
            if not loop.is_closed():
                loop.close()

    def test_audio_player_fallback_when_first_backend_exits(self):
        launched = []

        class FakeProc:
            def __init__(self, exit_code):
                self._exit_code = exit_code
                self.stdin = io.BytesIO()

            def poll(self):
                return self._exit_code

            def terminate(self):
                self._exit_code = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self._exit_code = -9

        popen_calls = []

        def fake_popen(args, stdin=None, stdout=None, stderr=None, bufsize=-1, env=None):
            cmd = args[0]
            launched.append(cmd)
            popen_calls.append((cmd, bufsize, env))
            if cmd == "paplay":
                if stderr:
                    stderr.write(b"Connection refused")
                    stderr.flush()
                return FakeProc(exit_code=1)
            return FakeProc(exit_code=None)

        sess = wm.WhiskerWebRTCSession("http://127.0.0.1:9999", "u1", "t1")
        with patch.object(wm.shutil, "which", side_effect=lambda c: f"/usr/bin/{c}" if c in ("paplay", "ffplay") else None), \
             patch.object(wm.subprocess, "Popen", side_effect=fake_popen):
            started = sess._start_audio_player()
            self.assertTrue(started)
            self.assertEqual(launched, ["paplay", "ffplay"])
            self.assertEqual(popen_calls[0][1], 0)
            self.assertEqual(popen_calls[0][2].get("PULSE_LATENCY_MSEC"), "40")
            self.assertEqual(popen_calls[1][1], 0)
            self.assertEqual(sess._audio_player_cmd, "ffplay")
            self.assertIn("paplay", sess._failed_audio_players)
            sess._stop_audio_player()

    def test_frame_to_pcm_s16_stereo_handles_single_frame_and_trims_padding(self):
        sess = wm.WhiskerWebRTCSession("http://127.0.0.1:9999", "u1", "t1")
        padded_plane = types.SimpleNamespace(to_bytes=lambda: b"\x01\x02\x03\x04" * 2 + b"\xaa\xbb\xcc\xdd")
        fake_frame = types.SimpleNamespace(planes=[padded_plane], samples=2)
        sess.audio_resampler = types.SimpleNamespace(resample=lambda f: fake_frame)
        chunks = sess._frame_to_pcm_s16_stereo(object())
        self.assertEqual(chunks, [b"\x01\x02\x03\x04" * 2])

    def test_summarize_sdp_extracts_media_setup_and_candidates(self):
        sdp = (
            "v=0\r\n"
            "a=group:BUNDLE 0 1\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 97\r\n"
            "a=mid:0\r\n"
            "a=setup:active\r\n"
            "a=sendonly\r\n"
            "a=candidate:1 1 udp 123 192.168.1.5 5000 typ host\r\n"
            "m=audio 9 UDP/TLS/RTP/SAVPF 96\r\n"
            "a=mid:1\r\n"
            "a=setup:active\r\n"
            "a=recvonly\r\n"
        )
        summary = wm._summarize_sdp(sdp)
        self.assertIn("video(mid=0,dir=sendonly,setup=active)", summary)
        self.assertIn("audio(mid=1,dir=recvonly,setup=active)", summary)
        self.assertIn("BUNDLE 0 1", summary)
        self.assertIn("cands=1", summary)

    def test_pulse_audio_source_falls_back_to_parec(self):
        sentinel_track = object()
        with patch.object(wm, "AIORTC_AVAILABLE", True), \
             patch.object(wm.shutil, "which", side_effect=lambda c: "/usr/bin/parec" if c == "parec" else None), \
             patch.object(wm, "SubprocessAudioTrack", return_value=sentinel_track) as mock_sub:
            track = wm.create_audio_source_track("pulse")
            self.assertIs(track, sentinel_track)
            mock_sub.assert_called_once()
            self.assertEqual(mock_sub.call_args[0][0][0], "parec")

    def test_accept_incoming_call_forces_passive_server_role_on_actpass_offer(self):
        posts = []

        class DummyDtls:
            def __init__(self):
                self._role = "client"
                self.state = "new"
                self.transport = types.SimpleNamespace(state="new")

            def _set_role(self, role):
                self._role = role

            def on(self, evt):
                def dec(fn):
                    return fn
                return dec

        class DummyGui:
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                pass
            def close(self):
                pass

        class ActiveAnswerPC(FakeRTCPeerConnection):
            def __init__(self, configuration=None):
                super().__init__(configuration)
                self._dtls = DummyDtls()

            async def setRemoteDescription(self, desc):
                self.remoteDescription = desc
                self.transceivers = [
                    types.SimpleNamespace(kind="audio", mid="0", direction="sendrecv", receiver=types.SimpleNamespace(transport=self._dtls)),
                    types.SimpleNamespace(kind="video", mid="1", direction="sendrecv", receiver=types.SimpleNamespace(transport=self._dtls)),
                ]

            async def createAnswer(self):
                return types.SimpleNamespace(
                    sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 96\r\na=setup:active\r\nm=video 9 UDP/TLS/RTP/SAVPF 97\r\na=setup:active\r\n",
                    type="answer"
                )

            async def setLocalDescription(self, desc):
                self.localDescription = desc

        sess = wm.WhiskerWebRTCSession("http://127.0.0.1:9999", "u1", "t1", "cli", "h1", "phone", "call_passive")
        sess._post_json = lambda ep, payload: posts.append((ep, payload)) or {"status": "ok"}

        loop = asyncio.new_event_loop()
        try:
            with patch.object(wm, "AIORTC_AVAILABLE", True), \
                 patch.object(wm, "RTCPeerConnection", ActiveAnswerPC), \
                 patch.object(wm, "RTCSessionDescription", lambda sdp, type: types.SimpleNamespace(sdp=sdp, type=type)), \
                 patch.object(wm, "RTCConfiguration", lambda iceServers: iceServers), \
                 patch.object(wm, "RTCIceServer", lambda urls: urls), \
                 patch.object(wm, "CallGui", DummyGui):
                ok = loop.run_until_complete(
                    sess.accept_incoming_call(
                        offer_sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 96\r\na=setup:actpass\r\nm=video 9 UDP/TLS/RTP/SAVPF 97\r\na=setup:actpass\r\n",
                        peer_name="phone",
                        call_id="call_passive"
                    )
                )
                self.assertTrue(ok)
                self.assertEqual(sess.pc._dtls._role, "server")
                sent_sdp = posts[0][1]["sdp"]
                self.assertIn("a=setup:passive", sent_sdp)
                self.assertNotIn("a=setup:active", sent_sdp)
                loop.run_until_complete(sess.async_cleanup())
        finally:
            if not loop.is_closed():
                loop.close()

    def test_subprocess_audio_track_recv_paces_without_next_timestamp(self):
        class FakePlane:
            def __init__(self):
                self.data = None
            def update(self, b):
                self.data = b

        class FakeAudioFrame:
            def __init__(self, format, layout, samples):
                self.format = format
                self.layout = layout
                self.samples = samples
                self.planes = [FakePlane()]
                self.sample_rate = None
                self.pts = None
                self.time_base = None

        fake_av = types.SimpleNamespace(AudioFrame=FakeAudioFrame)
        track = object.__new__(wm.SubprocessAudioTrack)
        track.sample_rate = 48000
        track.channels = 2
        track.samples_per_frame = 960
        track.frame_align = 4
        track.bytes_per_frame = 960 * 4
        track._closed = False
        track._start = None
        track._timestamp = 0
        track._leftover = bytearray()
        track.proc = types.SimpleNamespace(stdout=io.BytesIO(b"\x01\x02" * (960 * 2)))
        track._stderr_file = None

        loop = asyncio.new_event_loop()
        try:
            with patch.object(wm, "av", fake_av):
                f1 = loop.run_until_complete(track.recv())
                f2 = loop.run_until_complete(track.recv())
                self.assertEqual(f1.pts, 0)
                self.assertEqual(f2.pts, 960)
                self.assertEqual(f1.sample_rate, 48000)
                self.assertEqual(len(f1.planes[0].data), 960 * 4)
        finally:
            if not loop.is_closed():
                loop.close()

    def test_low_latency_audio_player_args(self):
        sess = wm.WhiskerWebRTCSession("http://127.0.0.1:9999", "u1", "t1")
        paplay_args = sess._build_audio_player_args("paplay")
        self.assertIn("--latency-msec=40", paplay_args)
        pw_args = sess._build_audio_player_args("pw-play")
        self.assertIn("--latency=40ms", pw_args)
        aplay_args = sess._build_audio_player_args("aplay")
        self.assertIn("--buffer-time=60000", aplay_args)
        self.assertIn("--period-time=15000", aplay_args)

    def test_subprocess_audio_track_drain_preserves_frame_alignment(self):
        track = object.__new__(wm.SubprocessAudioTrack)
        track.channels = 2
        track.frame_align = 4
        track.samples_per_frame = 4
        track.bytes_per_frame = 16
        track._closed = False
        track._leftover = bytearray()
        track.proc = types.SimpleNamespace(stdout=types.SimpleNamespace(fileno=lambda: 99))

        # 2 full frames (32 bytes) plus 3 trailing unaligned bytes -> keep 1 aligned frame (16 bytes)
        raw_chunk = b"AAAABBBBCCCCDDDD1111222233334444XYZ"
        reads = [raw_chunk]

        def fake_select(rlist, wlist, xlist, timeout):
            return ([99], [], []) if reads else ([], [], [])

        def fake_read(fd, n):
            return reads.pop(0) if reads else b""

        with patch.object(wm.select, "select", side_effect=fake_select), \
             patch.object(wm.os, "read", side_effect=fake_read):
            track._drain_stale_pipe_bytes(max_keep_frames=1)

        self.assertEqual(bytes(track._leftover), b"1111222233334444")

    def test_subprocess_audio_track_ring_buffer_keeps_freshest_frames(self):
        track = object.__new__(wm.SubprocessAudioTrack)
        track.channels = 2
        track.frame_align = 4
        track.samples_per_frame = 4
        track.bytes_per_frame = 16
        track._closed = False
        track._leftover = bytearray()
        track._frame_queue = wm.collections.deque(maxlen=2)
        track._q_cond = threading.Condition()
        track._q_eof = False
        frames = [b"A" * 16, b"B" * 16, b"C" * 16, b"D" * 16, b"E" * 16]
        track.proc = types.SimpleNamespace(stdout=io.BytesIO(b"".join(frames)))
        track._reader_loop()
        self.assertEqual(list(track._frame_queue), [b"D" * 16, b"E" * 16])
        self.assertTrue(track._q_eof)

    def test_local_preview_video_track_reformats_yuvj422p_to_yuv420p(self):
        class FakeFrame:
            def __init__(self, fmt_name, pts, tb, w=640, h=480):
                self.format = types.SimpleNamespace(name=fmt_name)
                self.pts = pts
                self.time_base = tb
                self.width = w
                self.height = h

            def reformat(self, format):
                return FakeFrame(format, None, None, self.width, self.height)

            def to_image(self):
                return "img"

        class FakeSource:
            def __init__(self):
                self._n = 0
            async def recv(self):
                self._n += 1
                return FakeFrame("yuvj422p", 0 if self._n == 1 else 15000000, "1/1000000")

        preview_items = []
        track = wm.LocalPreviewVideoTrack(FakeSource(), on_frame=preview_items.append)
        loop = asyncio.new_event_loop()
        try:
            with patch.object(wm, "av", object()):
                out1 = loop.run_until_complete(track.recv())
                out2 = loop.run_until_complete(track.recv())
                self.assertEqual(out1.format.name, "yuv420p")
                self.assertEqual(out1.pts, 0)
                self.assertEqual(out1.time_base, wm.Fraction(1, 90000))
                self.assertGreater(out2.pts, out1.pts)
                self.assertLess(out2.pts, 90000)  # Must NOT inherit 15s source PTS jump
                self.assertEqual(preview_items, ["img"])
        finally:
            if not loop.is_closed():
                loop.close()


if __name__ == "__main__":
    unittest.main()
