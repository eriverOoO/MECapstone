"""Load a complete configuration with early validation."""
from pathlib import Path
import math
import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "config.yaml"


def load_config(path: str | Path = DEFAULT_PATH) -> dict:
    with Path(path).open(encoding="utf-8") as handle:
        cfg = yaml.safe_load(handle)
    for section in ("input", "card", "chip", "quality", "orientation", "stability", "control", "output"):
        if not isinstance(cfg.get(section), dict):
            raise ValueError(f"Missing configuration section: {section}")
    if cfg["input"]["rotation"] not in (0, 90, 180, 270):
        raise ValueError("input.rotation must be 0, 90, 180 or 270")
    chip_model = cfg["chip"].get("learned_model")
    if chip_model is not None:
        if not isinstance(chip_model, str) or not chip_model:
            raise ValueError("chip.learned_model must be a model path or null")
        cfg["chip"]["learned_model"] = str((Path(path).resolve().parent / chip_model).resolve())
    height = cfg["input"].get("height")
    if height is not None and (type(height) is not int or height < 1):
        raise ValueError("input.height must be null or a positive integer")
    maximum=cfg["input"].get("max_dimension")
    if maximum is not None and (not isinstance(maximum,int) or isinstance(maximum,bool) or maximum<64):
        raise ValueError("input.max_dimension must be null or an integer >=64")
    homography = cfg["input"].setdefault("stage_homography", None)
    if homography is not None:
        if (not isinstance(homography, list) or len(homography) != 3 or
                not all(isinstance(row, list) and len(row) == 3 and
                        all(isinstance(v, (int, float)) and math.isfinite(v) for v in row) for row in homography)):
            raise ValueError("input.stage_homography must be null or a 3x3 list (tools/calibrate_stage.py)")
        (a, b, c), (d, e, f), (g, h, i) = homography
        if abs(a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)) < 1e-12:
            raise ValueError("input.stage_homography is singular; re-run tools/calibrate_stage.py")
    recognition=cfg.setdefault("recognition",{})
    if not isinstance(recognition,dict) or not isinstance(recognition.setdefault("enabled",False),bool):
        raise ValueError("recognition.enabled must be boolean")
    if recognition["enabled"]:
        model=recognition.get("model_path")
        if not isinstance(model,str) or not model.strip():
            raise ValueError("recognition.model_path is required when enabled")
        if not Path(model).is_absolute():
            recognition["model_path"]=str((Path(path).resolve().parent/model).resolve())
        for key,default in (("chip_threshold",.5),("card_threshold",.5),("chip_uncertain_threshold",0.),("ambiguity_margin",.15)):
            value=recognition.setdefault(key,default)
            if not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value) or not 0<=value<=1:
                raise ValueError(f"recognition.{key} must be in [0,1]")
        if recognition["chip_uncertain_threshold"]>recognition["chip_threshold"] or recognition["ambiguity_margin"]<0:
            raise ValueError("Invalid recognition uncertainty thresholds")
    for section, key, default in (("card", "reflective_stage", False),
                                  ("card", "contour_recovery", False),
                                  ("chip", "contact_verification", False),
                                  ("orientation", "report_pose", False),
                                  ("orientation", "stage_calibrated", True)):
        if not isinstance(cfg[section].setdefault(key, default), bool):
            raise ValueError(f"{section}.{key} must be boolean")
    if cfg["orientation"]["inlet"] not in ("right", "left", "up", "down"):
        raise ValueError("orientation.inlet must be right/left/up/down")
    for value in (cfg["input"]["width"], cfg["input"]["stride"], cfg["stability"]["frames"],
                  cfg["card"]["normalized_width"], cfg["control"]["max_recheck_frames"],
                  cfg["output"]["failure_interval_frames"]):
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError("Sizes and frame counts must be positive integers")
    hold = cfg["stability"].setdefault("hold_frames", 0)
    if not isinstance(hold, int) or isinstance(hold, bool) or hold < 0:
        raise ValueError("stability.hold_frames must be a nonnegative integer")
    for key in ("max_flips", "max_rotations"):
        if not isinstance(cfg["control"][key], int) or cfg["control"][key] < 0:
            raise ValueError(f"control.{key} must be a nonnegative integer")
    for key in ("action_timeout_seconds", "observation_timeout_seconds"):
        if cfg["control"][key] <= 0:
            raise ValueError(f"control.{key} must be positive")
    for section in ("card", "chip"):
        if not 0 < cfg[section]["min_area_fraction"] < cfg[section]["max_area_fraction"] < 1:
            raise ValueError(f"Invalid {section} area fractions")
        if not 0 < cfg[section]["min_score"] <= 1:
            raise ValueError(f"Invalid {section} min_score")
    matrix = cfg["orientation"]["image_to_stage"]
    if (len(matrix) != 3 or any(len(row) != 3 for row in matrix)
            or not all(math.isfinite(float(v)) for row in matrix for v in row)):
        raise ValueError("image_to_stage must be a finite 3x3 homography")
    # Determinant without importing vision dependencies.
    a,b,c = matrix[0]; d,e,f = matrix[1]; g,h,i = matrix[2]
    if abs(a*(e*i-f*h)-b*(d*i-f*g)+c*(d*h-e*g)) < 1e-10:
        raise ValueError("image_to_stage is singular")
    if not 0 < cfg["orientation"]["center_dead_zone"] < 1:
        raise ValueError("center_dead_zone must lie between 0 and 1")
    if not 0 < cfg["orientation"]["max_axis_angle_deg"] < 90:
        raise ValueError("max_axis_angle_deg must lie between 0 and 90")
    roi = cfg["card"]["fixed_roi"]
    if roi is not None and (not isinstance(roi,(list,tuple)) or len(roi) != 4
                            or any(not isinstance(v,int) or isinstance(v,bool) for v in roi)
                            or min(roi[:2]) < 0 or min(roi[2:]) <= 0):
        raise ValueError("fixed_roi must be integer [nonnegative x,y, positive width,height]")
    padding = cfg["card"].setdefault("roi_padding_fraction",.10)
    if (not isinstance(padding,(int,float)) or isinstance(padding,bool)
            or not math.isfinite(padding) or not 0 <= padding <= .50):
        raise ValueError("roi_padding_fraction must be between 0 and 0.50")
    background=cfg["card"].setdefault("background",{})
    if not isinstance(background,dict):
        raise ValueError("card.background must be a mapping")
    if not isinstance(background.setdefault("enabled",True),bool):
        raise ValueError("card.background.enabled must be boolean")
    reference=background.setdefault("reference_image",None)
    if reference is not None:
        if not isinstance(reference,str) or not reference.strip():
            raise ValueError("card.background.reference_image must be a path string or null")
        if not Path(reference).is_absolute():
            background["reference_image"]=str((Path(path).resolve().parent/reference).resolve())
    for key,default in (("luminance_delta",18.),("chroma_delta",14.),("neutral_chroma_max",18.)):
        value=background.setdefault(key,default)
        if not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value) or not 0<value<256:
            raise ValueError(f"card.background.{key} must lie between 0 and 256")
    value=background.setdefault("min_rectangularity",.80)
    if not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value) or not .5<=value<=1:
        raise ValueError("card.background.min_rectangularity must be in [0.5,1]")
    chip = cfg["chip"]
    thresholds = chip.get("contact_edge_thresholds", (35, 100))
    if (not isinstance(thresholds, (list, tuple)) or len(thresholds) != 2
            or any(type(value) is not int for value in thresholds)
            or not 0 < thresholds[0] < thresholds[1] <= 255):
        raise ValueError("chip.contact_edge_thresholds must be two increasing integers in [1,255]")
    for key in ("position_filter","edge_candidates","large_wide_filter"):
        if not isinstance(chip.setdefault(key,True),bool):
            raise ValueError(f"chip.{key} must be boolean")
    for key,default,lower,upper in (("large_wide_area_min",.028,0,1),("large_wide_aspect_min",1.50,1,3)):
        value=chip.setdefault(key,default)
        if (not isinstance(value,(int,float)) or isinstance(value,bool)
                or not math.isfinite(value) or not lower<value<upper):
            raise ValueError(f"chip.{key} must be finite and between {lower} and {upper}")
    region = chip.setdefault("expected_region",[.12,.32,.32,.58])
    confirmation = chip.get("confirmation_region")
    if confirmation is not None and (
            not isinstance(confirmation, list) or len(confirmation) != 4
            or not all(type(v) in (int, float) and math.isfinite(v) for v in confirmation)
            or not (0 <= confirmation[0] < confirmation[2] < .5 and 0 <= confirmation[1] < confirmation[3] <= 1)):
        raise ValueError("chip.confirmation_region must be a normalized rectangle on the left half or null")
    margin = chip.setdefault("position_margin",[.02,.04])
    if (not isinstance(region,(list,tuple)) or len(region)!=4
            or not all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) for v in region)
            or not 0<=region[0]<region[2]<.5 or not 0<=region[1]<region[3]<=1):
        raise ValueError("chip.expected_region must be normalized [x1,y1,x2,y2] on the left half")
    if (not isinstance(margin,(list,tuple)) or len(margin)!=2
            or not all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) and 0<=v<=.20 for v in margin)
            or region[2]+margin[0]>=.5):
        raise ValueError("chip.position_margin must contain x/y tolerances in [0,0.20] without joining both regions")
    return cfg
