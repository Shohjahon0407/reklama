import pytest

from tv import manifest as mf
from tv.capture import DrmBlocked, input_plan

MPD = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic" timeShiftBufferDepth="PT48S">
 <Period id="p0">
  <AdaptationSet mimeType="video/mp4" contentType="video">
   <Representation id="v1" bandwidth="2500000" width="1280" height="720" codecs="avc1.64001f"/>
   <Representation id="v2" bandwidth="800000" width="640" height="360"/>
   <Representation id="v3" bandwidth="5000000" width="1920" height="1080"/>
  </AdaptationSet>
  <AdaptationSet mimeType="audio/mp4" lang="rus"><Representation id="a1" bandwidth="96000"/></AdaptationSet>
  <AdaptationSet mimeType="audio/mp4" lang="uzb"><Representation id="a2" bandwidth="96000"/></AdaptationSet>
 </Period>
</MPD>"""


def test_dash_lowest_video_and_uzbek_audio(settings):
    info = mf.inspect(MPD)
    assert info.format == "dash" and info.type == "dynamic" and not info.protected
    assert info.time_shift_buffer_sec == 48
    v, a = mf.choose(info, 480, ["uzb", "uz", "rus"])
    assert (v.rep_id, v.index, v.height) == ("v2", 1, 360)
    assert (a.lang, a.index) == ("uzb", 1)
    _, url, maps, chosen = input_plan("https://x/index.mpd", MPD, settings)
    assert maps == ["-map", "0:v:1", "-map", "0:a:1"] and chosen["video"] == [640, 360, 800000]


@pytest.mark.parametrize("snippet,marker", [
    ('<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>', "ContentProtection"),
    ('<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>', "widevine"),
    ('<cenc:pssh>AAAA</cenc:pssh><x cenc:default_KID="1"/>', "cenc"),
])
def test_any_protection_marker_stops_recording(settings, snippet, marker):
    text = MPD.replace('<AdaptationSet mimeType="video/mp4" contentType="video">',
                       f'<AdaptationSet mimeType="video/mp4" contentType="video">{snippet}')
    assert marker in mf.inspect(text).protection
    with pytest.raises(DrmBlocked):
        input_plan("https://x/index.mpd", text, settings)


def test_hls_variants_and_encrypted_key(settings):
    master = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720\nhi/index.m3u8\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=600000,RESOLUTION=640x360\nlo/index.m3u8\n")
    info, url, maps, _ = input_plan("https://h/master.m3u8?x=1", master, settings)
    assert url == "https://h/lo/index.m3u8" and not info.protected
    assert mf.inspect("#EXTM3U\n#EXT-X-KEY:METHOD=NONE\n").protection == []
    assert mf.inspect('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k"\n').protection == ["hls-key"]


def test_iso_duration():
    assert mf.iso_duration("PT1H2M3.5S") == 3723.5 and mf.iso_duration("PT48S") == 48
    assert mf.iso_duration(None) is None
