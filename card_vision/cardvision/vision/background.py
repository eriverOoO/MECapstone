"""Foreground fallback for a neutral stage or an explicit empty-stage reference."""
import cv2
import numpy as np

DEFAULTS={"enabled":True,"reference_image":None,"luminance_delta":18.,
          "chroma_delta":14.,"neutral_chroma_max":18.,"min_rectangularity":.80}


class StageBackground:
    def __init__(self, cfg: dict, *, compensate_exposure: bool = False):
        self.cfg={**DEFAULTS,**cfg}
        self.reference_lab: np.ndarray | None=None
        self.compensate_exposure = compensate_exposure

    @staticmethod
    def lab(frame: np.ndarray) -> np.ndarray:
        return cv2.cvtColor(cv2.GaussianBlur(frame,(5,5),0),cv2.COLOR_BGR2LAB).astype(np.float32)

    def set_reference(self, frame: np.ndarray | None) -> None:
        """Reference must be an empty-stage image prepared like the input frames."""
        self.reference_lab=None if frame is None else self.lab(frame)

    @staticmethod
    def compensate(light: np.ndarray) -> np.ndarray:
        samples = light[::4, ::4]
        offset = float(np.median(samples))
        if abs(offset) <= 45 and np.mean(np.abs(samples - offset) <= 8) >= .60:
            return light - offset
        return light

    def recovery_masks(self, frame: np.ndarray, bounds: tuple[int, int, int, int]):
        """Keep bright/dark foreground separate when glare joins the main mask."""
        x0, y0, x1, y1 = bounds
        difference = self.lab(frame[y0:y1, x0:x1]) - self.reference_lab[y0:y1, x0:x1]
        light = self.compensate(difference[:, :, 0])
        chroma = cv2.magnitude(difference[:, :, 1], difference[:, :, 2])
        light_delta = max(8., self.cfg["luminance_delta"] * .64)
        chroma_delta = max(8., self.cfg["chroma_delta"] * .75)
        modes = (light <= -light_delta, light >= light_delta, chroma >= chroma_delta,
                 (np.abs(light) >= light_delta) | (chroma >= chroma_delta))
        for selected in modes:
            mask = selected.astype(np.uint8) * 255
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
            full = np.zeros(frame.shape[:2], np.uint8)
            full[y0:y1, x0:x1] = mask
            yield full

    def foreground(self, frame: np.ndarray, bounds: tuple[int,int,int,int]) -> tuple[np.ndarray | None,str]:
        if not self.cfg["enabled"]:
            return None,"disabled"
        lab=self.lab(frame)
        x0,y0,x1,y1=bounds
        crop=lab[y0:y1,x0:x1]
        if self.reference_lab is not None:
            if self.reference_lab.shape!=lab.shape:
                raise ValueError("Empty-stage reference and input processing dimensions differ; use the same camera view")
            reference=self.reference_lab[y0:y1,x0:x1]
            method="background_reference"
        else:
            # A generously padded search window leaves visible stage around the
            # card. Sample its rim, never learn the stationary card as background.
            rim=max(2,round(min(crop.shape[:2])*.04))
            samples=np.concatenate((crop[:rim].reshape(-1,3),crop[-rim:].reshape(-1,3),
                                    crop[rim:-rim,:rim].reshape(-1,3),crop[rim:-rim,-rim:].reshape(-1,3)))
            reference=np.median(samples,axis=0)
            if np.linalg.norm(reference[1:]-128)>self.cfg["neutral_chroma_max"]:
                return None,"background_not_neutral"
            method="background_neutral"
        difference = crop - reference
        light = difference[:, :, 0]
        if self.reference_lab is not None and self.compensate_exposure:
            # A global auto-exposure change affects a majority of the fixed view.
            # Use a robust estimate so a localized card or reflection cannot set it.
            light = self.compensate(light)
        brightness = np.abs(light)
        chroma=np.linalg.norm(difference[:,:,1:],axis=2)
        mask=np.where((brightness>=self.cfg["luminance_delta"]) | (chroma>=self.cfg["chroma_delta"]),255,0).astype(np.uint8)
        mask=cv2.morphologyEx(mask,cv2.MORPH_OPEN,np.ones((3,3),np.uint8))
        mask=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((9,9),np.uint8))
        full=np.zeros(frame.shape[:2],np.uint8)
        full[y0:y1,x0:x1]=mask
        return full,method
