from pathlib import Path

import pytest

from resolve_workspace.modules import video_cloner_phase6_textplus_application as app


ROOT = Path(__file__).resolve().parents[1]


class Media:
    def __init__(self, path): self.path = path
    def GetClipProperty(self): return {"File Path": str(self.path)}


class Item:
    def __init__(self, start, duration, media=None, text=None, name="Text"):
        self.start, self.duration, self.media, self.text, self.name = start, duration, media, text, name
    def GetName(self): return self.name
    def GetStart(self): return self.start
    def GetEnd(self): return self.start + self.duration
    def GetDuration(self): return self.duration
    def GetLeftOffset(self): return self.start
    def GetMediaPoolItem(self): return self.media
    def GetProperty(self): return {"StyledText": self.text} if self.text is not None else {}
    def GetFusionCompCount(self): return 0
    def GetFusionCompNameList(self): return []


class Timeline:
    def __init__(self, name, uid, contract, texts):
        self.name, self.uid = name, uid
        self.video = {1: [Item(0, 10, Media(contract["proxy"]), name="cut")]}
        for row, text in zip(contract["titles"], texts):
            self.video.setdefault(row["lane"] + 1, []).append(Item(row["timeline_start"], row["duration"], text=text))
        self.audio = {1: [Item(0, 10, Media(contract["audio"]), name="audio")]}
    def GetName(self): return self.name
    def GetUniqueId(self): return self.uid
    def GetTrackCount(self, kind): return max((self.video if kind == "video" else self.audio), default=0)
    def GetItemListInTrack(self, kind, track): return list((self.video if kind == "video" else self.audio).get(track, []))
    def GetStartFrame(self): return 0
    def GetEndFrame(self): return 10
    def GetSetting(self, _): return "24"


class Folder:
    def GetName(self): return "Master"
    def GetClipList(self): return []
    def GetSubFolderList(self): return []


class Pool:
    def __init__(self, project, contract): self.project, self.contract, self.import_calls = project, contract, 0
    def GetRootFolder(self): return Folder()
    def ImportTimelineFromFile(self, _, options):
        self.import_calls += 1
        timeline = Timeline(options["timelineName"], f"imported-{self.import_calls}", self.contract, [None, None])
        self.project.timelines.append(timeline)
        return timeline


class Project:
    def __init__(self, contract, timelines):
        self.timelines, self.current = timelines, timelines[0] if timelines else None
        self.pool = Pool(self, contract)
    def GetName(self): return "Unseen Reel #4"
    def GetMediaPool(self): return self.pool
    def GetCurrentTimeline(self): return self.current
    def SetCurrentTimeline(self, timeline): self.current = timeline; return True
    def GetTimelineCount(self): return len(self.timelines)
    def GetTimelineByIndex(self, index): return self.timelines[index - 1]


class Manager:
    def __init__(self, project): self.project, self.save_count = project, 0
    def GetCurrentProject(self): return self.project
    def SaveProject(self): self.save_count += 1; return True


class Resolve:
    def __init__(self, project): self.manager = Manager(project)
    def GetProjectManager(self): return self.manager


@pytest.fixture
def contract(tmp_path):
    proxy, audio, fcpxml = tmp_path / "proxy.mp4", tmp_path / "audio.wav", tmp_path / "timeline.fcpxml"
    for path in (proxy, audio, fcpxml): path.write_bytes(b"x")
    xml = {
        "timeline_name": "VC_UNSEEN_REEL_REVIEW", "fps": 24, "duration_frames": 10,
        "proxy": proxy, "audio": audio,
        "cuts": [{"name": "cut", "timeline_start": 0, "source_start": 0, "duration": 10}],
        "audio_rows": [{"name": "audio", "timeline_start": 0, "source_start": 0, "duration": 10}],
        "titles": [
            {"caption_id": "sub_001", "name": "caption-last", "text": "Last", "timeline_start": 0, "duration": 5, "lane": 1},
            {"caption_id": "sub_002", "name": "caption-year", "text": "year,", "timeline_start": 5, "duration": 5, "lane": 1},
        ],
        "title_lanes": [1], "flash_handoffs": [],
    }
    return {
        "xml": xml, "fcpxml": fcpxml, "manifest_path": tmp_path / "manifest.json",
        "artifact_set_sha256": "a" * 64, "textplus_fingerprint": "b" * 64,
        "fcpxml_sha256": "c" * 64, "report_sha256": "d" * 64,
        "application_plan": {"caption_font_style_geometry": {"disposition": "apply", "position_mode": "detected_fcpx"}},
        "available_assets": {}, "limitations": {}, "editing_dna": None,
    }


def command(contract, run_id="run-1"):
    payload = {
        "selected_node": app.NODE, "import_permitted": True, "replace_existing_timeline": False,
        "save_project": True, "delete_permitted": False, "relink_permitted": False,
        "metadata_controller_permitted": False, "repository_root": str(ROOT),
        "manifest_path": str(contract["manifest_path"]), "expected_project": "Unseen Reel #4",
        "target_timeline_name": contract["xml"]["timeline_name"], "require_target_absent": False,
        **{key: contract[key] for key in ("artifact_set_sha256", "textplus_fingerprint", "fcpxml_sha256", "report_sha256")},
    }
    return {"task": app.TASK_ID, "mode": app.MODE, "run_id": run_id, "payload": payload}


def execute(monkeypatch, contract, project, run_id="run-1"):
    monkeypatch.setattr(app, "load_phase5_contract", lambda *_: contract)
    cmd = command(contract, run_id)
    return app.run(Resolve(project), {"run_id": run_id, "command": cmd})


def test_exact_readable_target_is_reused(monkeypatch, contract):
    target = Timeline(contract["xml"]["timeline_name"], "existing", contract["xml"], ["Last", "year,"])
    project = Project(contract["xml"], [target])
    result = execute(monkeypatch, contract, project)
    assert result["ok"] is True
    assert result["classification"] == "EXACT_TEXTPLUS_FULL_TIMELINE_REUSED"
    assert result["import_call_count"] == project.pool.import_calls == 0


def test_unobservable_occupied_target_imports_once_then_reuses_derivative(monkeypatch, contract):
    occupied = Timeline(contract["xml"]["timeline_name"], "user-original", contract["xml"], [None, None])
    project = Project(contract["xml"], [occupied])
    original = app.timeline_snapshot(occupied)
    first = execute(monkeypatch, contract, project)
    second = execute(monkeypatch, contract, project, "run-2")
    assert first["ok"] is second["ok"] is True
    assert first["classification"] == "NEW_CONTENT_ADDRESSED_TEXTPLUS_FULL_TIMELINE_IMPORTED"
    assert second["classification"] == "CONTENT_ADDRESSED_TEXTPLUS_FULL_TIMELINE_REUSED"
    assert project.pool.import_calls == 1 and len(project.timelines) == 2
    assert app.timeline_snapshot(occupied) == original
    assert first["target"]["caption_text_authority"] == "CONTENT_ADDRESSED_FCPXML_WITH_STRUCTURAL_READBACK"
    assert first["layers"]["caption_font_style_geometry"]["status"] == "applied"
    mismatch = first["occupied_target_mismatch"]["details"]
    assert {key: mismatch[key] for key in ("caption_id", "lane", "track_index", "expected_text", "actual_text", "media_type", "timeline_unique_id")} == {
        "caption_id": "sub_001", "lane": 1, "track_index": 2, "expected_text": "Last",
        "actual_text": None, "media_type": "title_generator", "timeline_unique_id": "user-original",
    }


def test_title_readback_distinguishes_mapping_from_content(contract):
    mapped = Timeline(contract["xml"]["timeline_name"], "mapped", contract["xml"], ["year,", "Last"])
    with pytest.raises(app.TargetMismatch) as caught:
        app.validate_target(mapped, contract["xml"])
    assert caught.value.details["reason"] == "incorrect_title_to_caption_mapping"
    mapped.video[2][0].text = "different"
    with pytest.raises(app.TargetMismatch) as caught:
        app.validate_target(mapped, contract["xml"])
    assert caught.value.details["reason"] == "genuine_content_mismatch"


def test_older_fcpxml_shape_is_reported_as_structural_mismatch(contract):
    older = Timeline(contract["xml"]["timeline_name"], "older", contract["xml"], ["Last", "year,"])
    older.video[2].pop()
    with pytest.raises(app.TargetMismatch) as caught:
        app.validate_target(older, contract["xml"])
    assert caught.value.code == "target_track_counts"
    assert caught.value.details["reason"] == "structure_mismatch_or_older_fcpxml"
    assert (caught.value.details["expected_titles"], caught.value.details["actual_titles"]) == (2, 1)
