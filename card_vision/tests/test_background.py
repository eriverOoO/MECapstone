"""Neutral-stage fallback and explicit-reference behavior, independent of card hue."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import cv2
import numpy as np
import yaml
from cardvision.config import load_config
from cardvision.sources import write_image
from cardvision.vision.card_detector import CardDetector
from cardvision.vision.pipeline import VisionPipeline

ROOT=Path(__file__).resolve().parents[1]


def card_on_stage(card_color=(170,170,170),background_color=(230,230,230)) -> np.ndarray:
    frame=np.full((540,960,3),background_color,np.uint8)
    cv2.rectangle(frame,(242,120),(718,420),card_color,-1)
    return frame


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.cfg=load_config()

    def test_gray_and_colored_cards_work_when_edge_detection_fails(self):
        for color in ((120,120,120),(155,90,45),(30,30,30)):
            detector=CardDetector(self.cfg["card"])
            with self.subTest(color=color),patch.object(detector,"_edge_candidates",return_value=[]):
                result=detector.detect(card_on_stage(color))
                self.assertIsNotNone(result.quad)
                self.assertEqual(result.debug["card_method"],"background_neutral")
                self.assertLess(np.linalg.norm(result.quad.mean(axis=0)-[480,270]),3)
                self.assertIn("foreground_mask",result.debug)

    def test_same_gray_empty_stage_does_not_become_a_card(self):
        detector=CardDetector(self.cfg["card"])
        result=detector.detect(np.full((540,960,3),70,np.uint8))
        self.assertIsNone(result.quad)

    def test_colored_floor_does_not_trigger_automatic_neutral_fallback(self):
        detector=CardDetector(self.cfg["card"])
        frame=card_on_stage(background_color=(40,110,180))
        with patch.object(detector,"_edge_candidates",return_value=[]):
            result=detector.detect(frame)
        self.assertIsNone(result.quad)
        self.assertEqual(result.debug["background_reason"],"background_not_neutral")

    def test_explicit_reference_uses_brightness_for_gray_card_on_textured_stage(self):
        values=np.tile(np.linspace(35,105,960,dtype=np.uint8),(540,1))
        empty=np.repeat(values[:,:,None],3,axis=2)
        empty[::8]=np.clip(empty[::8].astype(int)+5,0,255).astype(np.uint8)
        frame=empty.copy()
        cv2.rectangle(frame,(242,120),(718,420),(170,170,170),-1)
        detector=CardDetector(self.cfg["card"])
        detector.set_background(empty)
        with patch.object(detector,"_edge_candidates",return_value=[]):
            result=detector.detect(frame)
        self.assertIsNotNone(result.quad)
        self.assertEqual(result.debug["card_method"],"background_reference")
        self.assertLess(np.linalg.norm(result.quad.mean(axis=0)-[480,270]),3)
        # Identical empty stage and small exposure changes must not imply presence.
        with patch.object(detector,"_edge_candidates",return_value=[]):
            self.assertIsNone(detector.detect(empty).quad)
            self.assertIsNone(detector.detect(np.clip(empty.astype(int)+3,0,255).astype(np.uint8)).quad)

    def test_reference_view_dimensions_are_checked(self):
        detector=CardDetector(self.cfg["card"])
        detector.set_background(np.zeros((400,640,3),np.uint8))
        with self.assertRaisesRegex(ValueError,"dimensions differ"):
            detector.detect(card_on_stage())

    def test_multiple_card_sized_foregrounds_are_ambiguous(self):
        frame=np.full((540,960,3),230,np.uint8)
        cv2.rectangle(frame,(80,160),(380,350),(80,80,80),-1)
        cv2.rectangle(frame,(560,160),(860,350),(80,80,80),-1)
        detector=CardDetector(self.cfg["card"])
        with patch.object(detector,"_edge_candidates",return_value=[]):
            result=detector.detect(frame)
        self.assertIsNone(result.quad)
        self.assertEqual(result.debug["card_method"],"ambiguous")

    def test_existing_edge_result_is_preferred(self):
        detector=CardDetector(self.cfg["card"])
        with patch.object(detector,"_background_candidates",side_effect=AssertionError("Fallback should not run")):
            result=detector.detect(card_on_stage())
        self.assertIsNotNone(result.quad)
        self.assertEqual(result.debug["card_method"],"edge")

    def test_stationary_card_is_not_learned_away(self):
        detector=CardDetector(self.cfg["card"])
        with patch.object(detector,"_edge_candidates",return_value=[]):
            for _ in range(4):
                self.assertIsNotNone(detector.detect(card_on_stage()).quad)

    def test_reference_path_uses_configuration_directory_and_common_preparation(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"data/test") as folder:
            directory=Path(folder)
            write_image(directory/"empty.png",np.full((540,960,3),230,np.uint8))
            cfg=load_config()
            cfg["input"]["width"]=640
            cfg["card"]["background"]["reference_image"]="empty.png"
            path=directory/"config.yaml"
            path.write_text(yaml.safe_dump(cfg),encoding="utf-8")
            pipeline=VisionPipeline(load_config(path))
            self.assertEqual(pipeline.card.background.reference_lab.shape,(360,640,3))
            with patch.object(pipeline.card,"_edge_candidates",return_value=[]):
                _,obs=pipeline.process_image(card_on_stage())
            self.assertTrue(obs.card_detected)
            self.assertEqual(obs.card_method,"background_reference")
            self.assertEqual(obs.record()["card_method"],"background_reference")

    def test_bad_background_configuration_is_rejected(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"data/test") as folder:
            path=Path(folder)/"config.yaml"
            for key,value in (("enabled",1),("reference_image",12),("luminance_delta",0),
                              ("chroma_delta",float("nan")),("min_rectangularity",.2)):
                cfg=load_config()
                cfg["card"]["background"][key]=value
                path.write_text(yaml.safe_dump(cfg),encoding="utf-8")
                with self.subTest(key=key,value=value),self.assertRaises(ValueError):
                    load_config(path)


if __name__=="__main__":
    unittest.main()
