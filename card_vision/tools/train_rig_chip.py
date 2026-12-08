"""Train and evaluate a contact detector on synthetic turntable camera frames."""
import argparse
import copy
import json
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from zipfile import ZipFile

import cv2
import numpy as np

from cardvision.config import load_config
from cardvision.sources import read_image, write_image
from cardvision.vision.hog_detector import iou, make_hog
from cardvision.vision.learned_chip import LearnedChip
from cardvision.vision.pipeline import VisionPipeline
from tools.rig_augmentation import SCENES, render_scene


ROOT = Path(__file__).resolve().parents[1]
SIZE = (384, 242)
CORNERS = np.float32([[0, 0], [383, 0], [383, 241], [0, 241]])
# Hand-marked on a 300 x 200 review image. Chips are labels for visible contacts,
# independent of whether the issuer calls that card surface the front.
CARDS = {
    "aircash_back": (((17, 17), (283, 17), (283, 185), (17, 185)), None),
    "aircash_front": (((17, 17), (282, 17), (282, 185), (17, 185)), (46, 73, 35, 27)),
    "jago_back": (((32, 6), (276, 6), (288, 192), (12, 192)), None),
    "jago_front": (((32, 5), (278, 5), (293, 190), (6, 190)), (155, 23, 41, 25)),
    "nh_back": (((60, 35), (193, 34), (196, 155), (58, 155)), None),
    "nh_front": (((70, 38), (203, 37), (204, 161), (68, 161)), (83, 78, 23, 29)),
    "piraeus_master_back": (((24, 12), (275, 12), (275, 190), (24, 190)), None),
    "piraeus_master_front": (((24, 12), (274, 12), (274, 189), (24, 189)), (149, 29, 41, 26)),
    "piraeus_visa_back": (((17, 16), (283, 16), (283, 183), (17, 183)), None),
    "piraeus_visa_front": (((17, 16), (283, 16), (283, 183), (17, 183)), (47, 73, 35, 26)),
    "plain_back": (((58, 112), (180, 62), (238, 105), (107, 166)), None),
    "sbi_back": (((24, 23), (275, 23), (279, 177), (25, 180)), None),
    "sbi_front": (((26, 19), (271, 21), (275, 177), (24, 175)), (49, 68, 42, 37)),
}
HOLDOUT = ("aircash_", "sbi_")


def transform_box(box, matrix):
    x, y, w, h = box
    corners = np.float32([[[x, y], [x + w, y], [x + w, y + h], [x, y + h]]])
    return cv2.boundingRect(cv2.perspectiveTransform(corners, matrix)[0])


def load_cards(folder):
    result = {}
    for name, (quad, box) in CARDS.items():
        im = read_image(folder / f"{name}.jpg")
        if im is None:
            raise OSError(f"Missing {name}.jpg; see data/test/topdown_kit/README.md")
        matrix = cv2.getPerspectiveTransform(np.float32(quad), CORNERS)
        card = cv2.warpPerspective(cv2.resize(im, (300, 200)), matrix, SIZE)
        result[name] = card, transform_box(box, matrix) if box else None
    return result


def sample_card(rng, index):
    base = rng.integers(35, 215, 3).tolist()
    card = np.full((SIZE[1], SIZE[0], 3), base, np.uint8)
    for i in range(5):
        x, y = rng.integers((10, 20), (310, 200))
        cv2.putText(card, ("DEMO", "SAMPLE", "TEST", "CARD", "NOT VALID")[i], (x, y),
                    cv2.FONT_HERSHEY_SIMPLEX, .55, rng.integers(30, 225, 3).tolist(), 1, cv2.LINE_AA)
    color = rng.integers(35, 210, 3).tolist()
    cv2.circle(card, (325, 182), int(rng.integers(12, 24)), color, -1, cv2.LINE_AA)
    if index % 2:
        return card, None
    x, y = rng.integers((44, 65), (88, 133))
    w, h = rng.integers((36, 32), (60, 53))
    metal = [(120, 167, 204), (173, 175, 176), (122, 143, 157)][(index // 2) % 3]
    border = tuple(int(val * .56) for val in metal)
    cv2.rectangle(card, (x, y), (x + w, y + h), metal, -1)
    cv2.rectangle(card, (x, y), (x + w, y + h), border, 1, cv2.LINE_AA)
    for fraction in (.32, .65):
        iy = y + round(h * fraction)
        cv2.line(card, (x + 1, iy), (x + w - 1, iy), border, 1, cv2.LINE_AA)
    for fraction in (.31, .66):
        ix = x + round(w * fraction)
        cv2.line(card, (ix, y + 1), (ix, y + h - 1), border, 1, cv2.LINE_AA)
    return card, (x, y, w, h)


def make_scene(card, rng, angle, tape):
    height, width = 540, 960
    back = np.full((height, width, 3), int(rng.integers(119, 188)), np.uint8)
    center = (480, 294)
    cv2.circle(back, center, 166, (88, 91, 93), 3, cv2.LINE_AA)
    cv2.circle(back, center, 158, (164, 165, 165), -1, cv2.LINE_AA)
    theta = np.radians(angle)
    rotation = np.array([[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]])
    corners = (CORNERS - [191.5, 120.5]) @ rotation.T * rng.uniform(.46, .69)
    corners[:, 1] *= rng.uniform(.87, 1.04)
    corners += rng.uniform(-6, 6, (4, 2)) + np.array(center) + rng.uniform(-18, 18, 2)
    matrix = cv2.getPerspectiveTransform(CORNERS, corners.astype(np.float32))
    cv2.warpPerspective(card, matrix, (width, height), back, borderMode=cv2.BORDER_TRANSPARENT)
    if tape:
        film = back.copy()
        x = int(rng.integers(375, 570))
        slant = int(rng.integers(-98, 100))
        ribbon_width = int(rng.integers(18, 43))
        quad = np.int32([[x, 140], [x + ribbon_width, 140],
                         [x + slant + ribbon_width, 445], [x + slant, 445]])
        cv2.fillConvexPoly(film, quad, (235, 239, 242))
        cv2.polylines(film, [quad], True, (251, 251, 251), 2, cv2.LINE_AA)
        blend = rng.uniform(.13, .50)
        back = cv2.addWeighted(back, 1 - blend, film, blend, 0)
    if rng.random() < .55:
        back = cv2.GaussianBlur(back, (3, 3), rng.uniform(.35, 1.15))
    lut = np.uint8(np.clip(np.arange(256) * rng.uniform(.70, 1.25) + rng.uniform(-18, 28), 0, 255))
    return cv2.LUT(back, lut), matrix


def feature(hog, gray, box):
    x, y, w, h = box
    patch = gray[y:y + h, x:x + w]
    return hog.compute(cv2.resize(patch, (32, 32), interpolation=cv2.INTER_AREA)).ravel()


def fit_svm(features, labels):
    svm = cv2.ml.SVM_create()
    svm.setKernel(cv2.ml.SVM_LINEAR)
    svm.setType(cv2.ml.SVM_C_SVC)
    svm.setC(.08)
    svm.setClassWeights(np.float32([1, 2]))
    patches = np.asarray(features, np.float32)
    svm.train(patches, cv2.ml.ROW_SAMPLE, np.array(labels, np.int32))
    rho, alpha, _ = svm.getDecisionFunction(0)
    weight = (alpha @ svm.getSupportVectors()).ravel()
    decision = patches[np.asarray(labels) == 1] @ weight - rho
    sign = 1 if decision.mean() > 0 else -1
    return np.r_[weight, -rho].astype(np.float32) * sign


def projected_quad(matrix):
    return cv2.perspectiveTransform(CORNERS.reshape(1, 4, 2), matrix)[0]


def axis_angle(quad):
    axis = ((quad[1] - quad[0]) + (quad[2] - quad[3])) / 2
    return float(np.degrees(np.arctan2(axis[1], axis[0])) % 180)


def contact_center(box):
    return (box[0] + box[2] / 2, box[1] + box[3] / 2) if box else None


def export_scene(archive, split, index, scenario, name, scene, matrix, truth):
    ok, image = cv2.imencode(".jpg", scene, [cv2.IMWRITE_JPEG_QUALITY, 87])
    if not ok:
        raise OSError("Could not encode generated sample")
    file = f"{split}/{index:05d}.jpg"
    archive.writestr(file, image.tobytes())
    quad = projected_quad(matrix)
    return {"file": file, "case": scenario, "card": name, "card_quad": quad.tolist(),
            "axis_deg": axis_angle(quad), "chip_box": transform_box(truth, matrix) if truth else None}


def training_frame(card, truth, rng, index, stress):
    angle = rng.uniform(-180, 180)
    if not stress:
        image, matrix = make_scene(card, rng, angle, index % 4 != 0)
        return image, matrix, "tape" if index % 4 != 0 else "clean"
    # Balanced conditions, rotated independently of the card source index.
    scenario = SCENES[(index + index // len(SCENES)) % len(SCENES)]
    scene = render_scene(card, rng, angle, scenario, contact_center(truth))
    return scene.frame, scene.transform, scenario


def training_card(sources, rng, index, stress):
    if index % 3 == 0:
        return "generated_card", sample_card(rng, index)
    source_index = index // 3 * 2 + index % 3 - 1 if stress else index
    return sources[source_index % len(sources)]


def train(cards, rng, scenes, model, stress=False, archive=None):
    hog = make_hog("chip")
    features, labels = [], []
    training = [(name, item) for name, item in cards.items() if not name.startswith(HOLDOUT)]
    manifest = []
    for index in range(scenes):
        name, (card, truth) = training_card(training, rng, index, stress)
        scene, matrix, scenario = training_frame(card, truth, rng, index, stress)
        if archive is not None:
            manifest.append(export_scene(archive, "train", index, scenario, name, scene, matrix, truth))
        normal = cv2.warpPerspective(scene, np.linalg.inv(matrix), SIZE)
        gray = cv2.cvtColor(normal, cv2.COLOR_BGR2GRAY)
        if truth:
            for _ in range(5):
                x, y, w, h = truth
                px, py = rng.integers(0, 8, 2)
                dx, dy = rng.integers(-4, 5, 2)
                box = x - px + dx, y - py + dy, w + 2 * px, h + 2 * py
                features.append(feature(hog, gray, box))
                labels.append(1)
        for _ in range(12 if stress else 24):
            w, h = rng.integers((37, 31), (73, 68))
            x, y = rng.integers((0, 0), (SIZE[0] - w, SIZE[1] - h))
            box = x, y, w, h
            if not truth or iou(box, truth) < .17:
                features.append(feature(hog, gray, box))
                labels.append(-1)
    hard_count = 0
    for _ in range(2):
        np.savez_compressed(model, weights=fit_svm(features, labels), threshold=.2)
        detector = LearnedChip(model)
        for index in range(scenes // 2):
            _, (card, truth) = training_card(training, rng, index, stress)
            scene, matrix, _ = training_frame(card, truth, rng, index, stress)
            normal = cv2.warpPerspective(scene, np.linalg.inv(matrix), SIZE)
            gray = cv2.cvtColor(normal, cv2.COLOR_BGR2GRAY)
            for box, _ in detector.detect(gray):
                if not truth or iou(box, truth) < .22:
                    features.append(feature(hog, gray, box))
                    labels.append(-1)
                    hard_count += 1
    if archive is not None:
        archive.writestr("train.jsonl", "".join(json.dumps(row) + "\n" for row in manifest))
    return fit_svm(features, labels), len(labels), hard_count


def evaluate(cards, model, seed, per_side, output):
    rng = np.random.default_rng(seed)
    cfg = load_config(ROOT / "config_turntable.yaml")
    cfg["chip"].pop("learned_model", None)
    baseline = VisionPipeline(cfg)
    trial_cfg = copy.deepcopy(cfg)
    trial_cfg["chip"]["learned_model"] = str(model)
    trial = VisionPipeline(trial_cfg)
    counts = {name: dict(tp=0, fn=0, tn=0, fp=0, wrong_chip=0, outline=0, axis_within_3deg=0,
                         tape_chip_total=0, tape_chip_located=0, tape_no_chip_total=0, tape_false_chip=0,
                         ms=0.) for name in ("rules", "hybrid")}
    displayed = []
    for name, (card, truth) in cards.items():
        if not name.startswith(HOLDOUT):
            continue
        for index in range(per_side):
            tape = index % 4 != 0
            scene, matrix = make_scene(card, rng, rng.uniform(-180, 180), tape)
            expected = transform_box(truth, matrix) if truth else None
            quad = cv2.perspectiveTransform(CORNERS.reshape(1, 4, 2), matrix)[0]
            axis = ((quad[1] - quad[0]) + (quad[2] - quad[3])) / 2
            expected_angle = np.degrees(np.arctan2(axis[1], axis[0]))
            for label, pipeline in (("rules", baseline), ("hybrid", trial)):
                start = perf_counter()
                _, observation = pipeline.process_image(scene)
                counter = counts[label]
                counter["ms"] += (perf_counter() - start) * 1000
                counter["outline"] += int(observation.card_detected)
                if observation.card_axis_angle_deg is not None:
                    error = (observation.card_axis_angle_deg - expected_angle + 90) % 180 - 90
                    counter["axis_within_3deg"] += int(abs(error) <= 3.)
                present = observation.chip_presence == "PRESENT"
                if truth:
                    located = present and iou(cv2.boundingRect(observation.chip_polygon.astype(np.float32)), expected) >= .25
                    counter["tp" if located else "fn"] += 1
                    counter["wrong_chip"] += int(present and not located)
                    if tape:
                        counter["tape_chip_total"] += 1
                        counter["tape_chip_located"] += int(located)
                else:
                    counter["fp" if present else "tn"] += 1
                    if tape:
                        counter["tape_no_chip_total"] += 1
                        counter["tape_false_chip"] += int(present)
                if label == "hybrid" and index in (0, 1):
                    display = scene.copy()
                    if observation.card_quad is not None:
                        cv2.polylines(display, [observation.card_quad.astype(np.int32)], True, (255, 180, 40), 3)
                    if present:
                        cv2.polylines(display, [observation.chip_polygon.astype(np.int32)], True, (50, 235, 80), 3)
                    cv2.putText(display, f"{name}  {observation.chip_presence}", (20, 35), 0, .8, (255, 255, 255), 2)
                    displayed.append(cv2.resize(display, (480, 270)))
    write_image(output / "synthetic_preview.png", np.vstack([np.hstack(displayed[i:i+2]) for i in range(0, len(displayed), 2)]))
    for values in counts.values():
        n = sum(values[key] for key in ("tn", "tp", "fn", "fp"))
        values["mean_ms"] = round(values.pop("ms") / n, 2)
    return counts


def stress_metrics():
    return dict(frames=0, missing=0, full_outline=0, axis_within_3deg=0, axis_within_5deg=0,
                wrong_axis_over_15deg=0, chip_frames=0, chip_located=0, wrong_chip_position=0,
                no_chip_frames=0, false_chip=0, empty_frames=0, empty_false_outline=0)


def score_scene(counts, observation, true_quad, chip):
    counts["frames"] += 1
    if observation.card_quad is None:
        counts["missing"] += 1
    else:
        actual = observation.card_quad.astype(np.float32)
        intersection, _ = cv2.intersectConvexConvex(actual, true_quad)
        union = cv2.contourArea(actual) + cv2.contourArea(true_quad) - intersection
        full_outline = intersection >= .60 * union
        counts["full_outline"] += int(full_outline)
        error = abs((observation.card_axis_angle_deg - axis_angle(true_quad) + 90) % 180 - 90)
        counts["axis_within_3deg"] += int(full_outline and error <= 3)
        counts["axis_within_5deg"] += int(full_outline and error <= 5)
        counts["wrong_axis_over_15deg"] += int(error > 15)
    present = observation.chip_presence == "PRESENT"
    if chip:
        counts["chip_frames"] += 1
        correct = present and iou(cv2.boundingRect(observation.chip_polygon.astype(np.float32)), chip) >= .25
        counts["chip_located"] += int(correct)
        counts["wrong_chip_position"] += int(present and not correct)
    else:
        counts["no_chip_frames"] += 1
        counts["false_chip"] += int(present)


def evaluate_stress(cards, old_model, new_model, seed, per_case, output, archive):
    rng = np.random.default_rng(seed)
    config = load_config(ROOT / "config_turntable.yaml")
    pipelines = {}
    for key, model in (("previous", old_model), ("retrained", new_model),
                       ("previous_with_empty_reference", old_model), ("retrained_with_empty_reference", new_model)):
        mode = copy.deepcopy(config)
        mode["chip"]["learned_model"] = str(model)
        pipelines[key] = VisionPipeline(mode)
    by_case = {key: {case: stress_metrics() for case in SCENES} for key in pipelines}
    displayed, manifest = [], []
    index = 0
    for name, (card, truth) in cards.items():
        if not name.startswith(HOLDOUT):
            continue
        for case in SCENES:
            for trial in range(per_case):
                scene = render_scene(card, rng, rng.uniform(-180, 180), case, contact_center(truth),
                                     include_empty=trial % 6 == 0)
                true_quad = projected_quad(scene.transform)
                chip = transform_box(truth, scene.transform) if truth else None
                if archive is not None:
                    label = export_scene(archive, "test", index, case, name, scene.frame, scene.transform, truth)
                    reference_file = f"reference/{index:05d}.jpg"
                    ok, encoded = cv2.imencode(".jpg", scene.reference, [cv2.IMWRITE_JPEG_QUALITY, 87])
                    if not ok:
                        raise OSError("Could not encode empty-stage reference")
                    archive.writestr(reference_file, encoded.tobytes())
                    label["empty_reference"] = reference_file
                    manifest.append(label)
                index += 1
                for key, pipeline in pipelines.items():
                    if key.endswith("_with_empty_reference"):
                        pipeline.set_background(scene.reference)
                    _, observation = pipeline.process_image(scene.frame)
                    score_scene(by_case[key][case], observation, true_quad, chip)
                    if scene.empty_frame is not None:
                        _, empty = pipeline.process_image(scene.empty_frame)
                        by_case[key][case]["empty_frames"] += 1
                        by_case[key][case]["empty_false_outline"] += int(empty.card_detected)
                    if key == "previous_with_empty_reference" and trial == 0:
                        display = scene.frame.copy()
                        if observation.card_quad is not None:
                            cv2.polylines(display, [observation.card_quad.astype(np.int32)], True, (230, 160, 40), 3)
                        if observation.chip_presence == "PRESENT":
                            cv2.polylines(display, [observation.chip_polygon.astype(np.int32)], True, (50, 235, 80), 3)
                        estimate = observation.card_axis_angle_deg
                        caption = f"{case}  axis {estimate:.1f}" if estimate is not None else f"{case}  no outline"
                        cv2.rectangle(display, (0, 0), (960, 45), (23, 27, 29), -1)
                        cv2.putText(display, caption, (18, 31), 0, .85, (255, 255, 255), 2, cv2.LINE_AA)
                        displayed.append(cv2.resize(display, (295, 166)))
    if archive is not None:
        archive.writestr("test.jsonl", "".join(json.dumps(row) + "\n" for row in manifest))
    write_image(output / "surface_stress_preview.png", np.vstack([np.hstack(displayed[i:i + len(SCENES)])
                for i in range(0, len(displayed), len(SCENES))]))
    totals = {key: {field: sum(cases[case][field] for case in SCENES) for field in stress_metrics()}
              for key, cases in by_case.items()}
    return {"total": totals, "conditions": by_case}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--originals", type=Path, default=ROOT / "data/test/topdown_kit/images/originals")
    parser.add_argument("--model", type=Path, default=ROOT / "models/rig_chip.npz")
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/rig_training")
    parser.add_argument("--scenes", type=int, default=600)
    parser.add_argument("--threshold", type=float, default=1.15)
    parser.add_argument("--eval-seed", type=int, default=47)
    parser.add_argument("--surface-stress", action="store_true")
    parser.add_argument("--baseline-model", type=Path, default=ROOT / "models/rig_chip.npz")
    parser.add_argument("--per-case", type=int, default=24)
    parser.add_argument("--dataset", type=Path, help="Export images and geometric labels into this ZIP")
    parser.add_argument("--evaluate-only", action="store_true", help="Evaluate an existing surface-stress model")
    args = parser.parse_args()
    if args.scenes < 30 or args.per_case < 1:
        parser.error("Use at least 30 training scenes and 1 test scene per case")
    if args.surface_stress and args.model.resolve() == args.baseline_model.resolve():
        parser.error("Use a separate --model path for surface stress training")
    cv2.setNumThreads(2)
    args.output.mkdir(parents=True, exist_ok=True)
    cards = load_cards(args.originals)
    if args.evaluate_only:
        if not args.surface_stress or args.dataset:
            parser.error("--evaluate-only requires --surface-stress and leaves the dataset ZIP untouched")
        path = args.output / "metrics.json"
        report = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        for field, value in (("evaluation_seed", args.eval_seed), ("held_out_scenes_per_side", args.per_case * len(SCENES))):
            report[field] = value
        report["evaluation"] = evaluate_stress(cards, args.baseline_model, args.model, args.eval_seed,
                                               args.per_case, args.output, None)
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report["evaluation"]["total"], indent=2))
        return
    args.model.parent.mkdir(parents=True, exist_ok=True)
    dataset = ZipFile(args.dataset, "w") if args.dataset else nullcontext()
    with TemporaryDirectory(dir=args.model.parent) as directory, dataset as archive:
        staged = Path(directory) / "rig_chip.npz"
        weights, samples, hard_count = train(cards, np.random.default_rng(19), args.scenes, staged,
                                            args.surface_stress, archive)
        np.savez_compressed(staged, weights=weights, threshold=args.threshold)
        LearnedChip(staged)
        if archive is not None:
            archive.write(ROOT / "data/test/topdown_kit/sources.csv", "source_attribution.csv")
        report = {"train_scenes": 2 * args.scenes, "train_patches": samples, "hard_negatives": hard_count,
                  "held_out_cards": list(HOLDOUT), "held_out_scenes_per_side": 60,
                  "threshold": args.threshold, "evaluation_seed": args.eval_seed}
        if args.surface_stress:
            report["held_out_scenes_per_side"] = args.per_case * len(SCENES)
            report["evaluation"] = evaluate_stress(cards, args.baseline_model, staged, args.eval_seed,
                                                   args.per_case, args.output, archive)
        else:
            report["evaluation"] = evaluate(cards, staged, args.eval_seed, 60, args.output)
        staged.replace(args.model)
    (args.output / "metrics.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
