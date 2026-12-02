from pathlib import Path
from dji_auto_upload.offload import resolve_target_stage

def test_resolve_target_stage():
    default_base = Path("D:/DJI_UPLOAD")

    # DJI files
    b, cat = resolve_target_stage("DJI_20261108_001.MP4", default_base)
    assert b == Path("D:/DJI_UPLOAD")
    assert cat == "DJI"

    b, cat = resolve_target_stage("dji_fly_20261108.MP4", default_base)
    assert b == Path("D:/DJI_UPLOAD")
    assert cat == "DJI"

    # Ultra Muse pocket camera
    b, cat = resolve_target_stage("ULTRA_0001.MP4", default_base)
    assert b == Path("D:/ULTRA_UPLOAD")
    assert cat == "Ultra"

    b, cat = resolve_target_stage("ultra_pocket_clip.mov", default_base)
    assert b == Path("D:/ULTRA_UPLOAD")
    assert cat == "Ultra"

    # Camera files
    b, cat = resolve_target_stage("CAM_0042.MP4", default_base)
    assert b == Path("D:/CAMERA_UPLOAD")
    assert cat == "Camera"

    b, cat = resolve_target_stage("cam_broll.mp4", default_base)
    assert b == Path("D:/CAMERA_UPLOAD")
    assert cat == "Camera"

    # Generic other camera files fallback
    b, cat = resolve_target_stage("P8210071.JPG", default_base)
    assert b == Path("D:/CAMERA_UPLOAD")
    assert cat == "Camera"

    b, cat = resolve_target_stage("DSC00123.MP4", default_base)
    assert b == Path("D:/CAMERA_UPLOAD")
    assert cat == "Camera"

