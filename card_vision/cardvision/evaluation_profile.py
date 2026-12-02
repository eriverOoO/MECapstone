"""Transparent source-based dataset selection, separate from image inference."""
import json
from pathlib import Path


def load_profile(path: str | Path | None) -> dict | None:
    if path is None:
        return None
    profile=json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(profile,dict) or not isinstance(profile.get("sources"),dict):
        raise ValueError("Evaluation profile must contain a sources mapping")
    if not isinstance(profile.get("default_include",False),bool):
        raise ValueError("Profile default_include must be boolean")
    for key,rule in profile["sources"].items():
        if not isinstance(rule,dict) or not isinstance(rule.get("include"),bool) or not isinstance(rule.get("reason"),str):
            raise ValueError(f"Invalid profile rule for {key}")
    return profile


def source_rule(filename: str, profile: dict | None) -> dict:
    source_id=Path(filename.replace("\\","/")).stem.split("__")[0]
    if profile is None:
        return {"source_id":source_id,"include":True,"group":"all_sources","reason":"No profile selected"}
    rule=profile["sources"].get(source_id,{"include":profile.get("default_include",False),"group":"unlisted","reason":"Source is not listed in the evaluation profile"})
    return {"source_id":source_id,**rule}
