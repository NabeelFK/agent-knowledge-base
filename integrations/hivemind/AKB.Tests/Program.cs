using System.Text;
using System.Text.Json;
using HiveMind.AKB;

var failures = new List<string>();

void Assert(bool condition, string message)
{
    if (!condition)
    {
        failures.Add(message);
    }
}

void Run(string name, Action body)
{
    try
    {
        body();
        Console.WriteLine($"[PASS] {name}");
    }
    catch (Exception ex)
    {
        failures.Add($"{name}: {ex.Message}");
        Console.WriteLine($"[FAIL] {name}: {ex.Message}");
    }
}

Run("SettingsSaveLoadWithoutBomAndBounds", () =>
{
    var tempDir = Path.Combine(Path.GetTempPath(), "akb-hm-test-" + Guid.NewGuid().ToString("N"));
    Directory.CreateDirectory(tempDir);
    try
    {
        var file = Path.Combine(tempDir, "a-k-b.json");
        var settings = new AkbBridgeSettings
        {
            AkbExecutable = "  C:\\Tools\\akb.exe  ",
            ConfigPath = "  C:\\Work\\config.toml  ",
            CaptureDirectory = "  C:\\Capture  ",
            DefaultSearchMode = "invalid-mode",
            PollSeconds = 999,
        };
        settings.Save(file);

        var bytes = File.ReadAllBytes(file);
        Assert(!(bytes.Length >= 3 && bytes[0] == 0xEF && bytes[1] == 0xBB && bytes[2] == 0xBF), "Settings file must not write UTF-8 BOM");

        var loaded = AkbBridgeSettings.Load(file);
        Assert(loaded.AkbExecutable == "C:\\Tools\\akb.exe", "Executable path trimmed");
        Assert(loaded.ConfigPath == "C:\\Work\\config.toml", "Config path trimmed");
        Assert(loaded.DefaultSearchMode == "keyword", "Invalid search mode falls back to keyword");
        Assert(loaded.PollSeconds == 60, "Poll seconds clamped to 60");
    }
    finally
    {
        Directory.Delete(tempDir, recursive: true);
    }
});

Run("CliArgumentBuilderPreservesConfigAndArgumentArrays", () =>
{
    var settings = new AkbBridgeSettings { ConfigPath = "D:\\My Folder\\config.toml" };
    var args = AkbCliClient.BuildArguments(settings, ["inbox", "add", "--text", "hello; rm -rf /", "--json"]);
    Assert(args.Count == 7, $"Expected 7 args, got {args.Count}");
    Assert(args[0] == "--config" && args[1] == "D:\\My Folder\\config.toml", "Config flag prepended");
    Assert(args[5] == "hello; rm -rf /", "Untrusted text stays a single literal argument");
});

Run("JsonParsersDecodeTrayStatsSearchJobsAndPermissions", () =>
{
    var trayJson = """
    {
      "schema_version": 1,
      "monitor": {"state": "idle", "running": true, "paused": false, "active_stage": ""},
      "telegram": {"state": "connected", "label": "Connected", "enabled": true},
      "unattended_external": {
        "enabled": true,
        "requests_used_today": 12,
        "daily_request_limit": 50,
        "requests_remaining_today": 38,
        "daily_limit_reached": false,
        "failure_limit_reached": false,
        "notice": "Daily request allowance bounds dispatch count only and is not a guaranteed monetary spending limit."
      },
      "queue": {"total": 4, "active": 1, "eligible_now": 2, "reconciliation_required": 0},
      "startup": {"installed": true}
    }
    """;
    var snap = AkbJsonParsers.ParseTrayStatus(trayJson);
    Assert(snap.MonitorRunning && !snap.MonitorPaused, "Monitor running parsed");
    Assert(snap.UnattendedExternalEnabled && snap.UnattendedRemainingToday == 38, "Unattended remaining parsed");
    Assert(snap.QueueEligibleNow == 2 && snap.StartupInstalled, "Queue & startup parsed");

    var stateJson = AkbJsonParsers.FormatDashboardRunStateJson(true, false, true);
    using var stateDoc = JsonDocument.Parse(stateJson);
    Assert(stateDoc.RootElement.GetProperty("version").GetInt32() == 1, "ABI v1 dashboard state version");
    Assert(stateDoc.RootElement.GetProperty("isRunning").GetBoolean(), "ABI v1 isRunning");

    var longMsg = new string('x', 240);
    var actionJson = AkbJsonParsers.FormatDashboardActionResultJson(false, longMsg);
    using var actionDoc = JsonDocument.Parse(actionJson);
    Assert((actionDoc.RootElement.GetProperty("message").GetString() ?? "").Length < 160, "ABI v1 message capped under 160 chars");

    var detectJson = """
    {
      "schema_version": 1,
      "clients": [
        {"client": "claude-code", "display_name": "Claude Code", "detected": true, "executable": "claude.EXE", "version": "2.1.353"},
        {"client": "codex", "display_name": "OpenAI Codex", "detected": false, "executable": null, "version": null}
      ]
    }
    """;
    var detected = AkbJsonParsers.ParseDetectedAgents(detectJson);
    Assert(detected.ContainsKey("claude-code") && detected["claude-code"].Detected && detected["claude-code"].Version == "2.1.353", "Detected claude-code parsed");
    Assert(detected.ContainsKey("codex") && !detected["codex"].Detected, "Undetected codex parsed");

    var browseJson = """
    {
      "schema_version": 1,
      "mode": "browse",
      "page": {"total": 3, "limit": 2, "offset": 0, "returned": 2, "next_offset": 2},
      "results": [
        {"source_id": "manual-2", "title": "Newer Note", "category": "design", "platform": "manual", "saved_on": "2026-12-19", "match": {"excerpt": "Latest excerpt"}},
        {"source_id": "manual-1", "title": "Older Note", "category": "dev", "platform": "manual", "saved_on": "2026-12-18", "match": {"excerpt": ""}}
      ]
    }
    """;
    var page = AkbJsonParsers.ParseSearchPage(browseJson);
    Assert(page.Mode == "browse" && page.Total == 3 && page.NextOffset == 2, "Browse pagination parsed");
    Assert(page.Results.Count == 2 && page.Results[0].Snippet == "Latest excerpt", "Match excerpt parsed");
});

Run("ParseKnowledgeDetailHandlesManualImportAndProcessedRecord", () =>
{
    var manualGetJson = """
    {
      "schema_version": 1,
      "source_id": "manual-111",
      "title": "Spring Motion Reference",
      "category": "ui-ux",
      "platform": "manual",
      "source_type": "text",
      "creator": "Design Lab",
      "url": "https://example.com/spring",
      "saved_on": "2026-12-19",
      "status": "complete",
      "relevance": "relevant",
      "review_status": "clear",
      "tags": ["motion"],
      "knowledge": {"summary": [], "recommendations": [], "concepts": [], "claims": [], "technical_list": [], "prompts": [], "code": [], "screen_text": [], "synthesis": null},
      "observations": [],
      "imported": {
        "kind": "text",
        "description": "Smooth spring physics",
        "filename": null,
        "file": {"path": "C:\\ws\\library\\abc.txt", "state": "available", "bytes": 51},
        "text": "Spring easing cubic-bezier(0.22, 1, 0.36, 1) 280ms."
      },
      "resources": [],
      "visuals": [],
      "limitations": []
    }
    """;
    var manualEvJson = """
    {
      "schema_version": 1,
      "items": [
        {"evidence_id": "import-1", "kind": "caption", "origin": "user_supplied", "raw": "Spring easing cubic-bezier(0.22, 1, 0.36, 1) 280ms."}
      ]
    }
    """;
    var manual = AkbJsonParsers.ParseKnowledgeDetail(manualGetJson, manualEvJson);
    Assert(manual.ImportedText.Contains("cubic-bezier"), "Manual imported text parsed");
    Assert(manual.ImportedDescription == "Smooth spring physics", "Manual imported description parsed");
    Assert(manual.Creator == "Design Lab" && manual.Url == "https://example.com/spring", "Source metadata parsed");
    Assert(manual.EvidenceExcerpts.Count == 1 && manual.EvidenceExcerpts[0].Contains("import-1"), "Evidence root.items parsed");
    Assert(manual.SummaryText == "" && manual.Takeaways.Count == 0 && manual.Resources.Count == 0, "Empty processed sections stay empty");

    var processedGetJson = """
    {
      "schema_version": 1,
      "source_id": "instagram-222",
      "title": "CSS Grid Layout",
      "category": "development",
      "platform": "instagram",
      "source_type": "reel",
      "creator": "@cssdev",
      "url": "https://instagram.com/reel/abc",
      "saved_on": "2026-12-19",
      "status": "complete",
      "relevance": "relevant",
      "review_status": "clear",
      "tags": ["css", "grid"],
      "knowledge": {
        "summary": [{"text": "Use subgrid for aligned cards.", "quote": "Use subgrid for aligned cards.", "evidence_id": "transcript-1"}],
        "recommendations": [{"text": "Prefer repeat(auto-fit, minmax(240px, 1fr)).", "quote": "Prefer repeat(auto-fit, minmax(240px, 1fr)).", "evidence_id": "transcript-2"}],
        "concepts": [{"text": "CSS Subgrid", "quote": "CSS Subgrid", "evidence_id": "transcript-1"}],
        "claims": [],
        "technical_list": [],
        "prompts": [],
        "code": [{"text": "display: grid;", "quote": "display: grid;", "evidence_id": "ocr-1"}],
        "screen_text": [],
        "synthesis": {
          "overview": {"text": "Explains responsive card alignment with CSS Subgrid.", "evidence": ["transcript-1"]},
          "takeaways": [{"text": "Subgrid aligns nested card footers.", "evidence": ["transcript-1"]}],
          "applications": [{"text": "Apply grid-template-rows: subgrid to card rows.", "evidence": ["transcript-2"]}],
          "suggestions": [{"text": "Test narrow viewports alongside desktop."}]
        }
      },
      "observations": [{"frame_id": "frame-1", "seconds": 4.0, "text": "Code editor showing subgrid rule."}],
      "imported": null,
      "resources": [{"resource_id": "res-1", "type": "repo", "name": "subgrid-examples", "url": "https://github.com/example/subgrid", "content": "link_only", "source_ids": ["instagram-222"]}],
      "visuals": [{"visual_id": "visual-1", "frame_id": "frame-1", "review": "verified", "file": {"path": "C:\\ws\\visuals\\frame-1.png", "state": "available"}}],
      "limitations": [{"code": "synthesized", "message": "The synthesis is AKB's wording."}]
    }
    """;
    var processed = AkbJsonParsers.ParseKnowledgeDetail(processedGetJson, manualEvJson);
    Assert(processed.SummaryText.Contains("Explains responsive card alignment"), "Synthesis overview parsed");
    Assert(processed.Takeaways.Count == 1 && processed.Takeaways[0].Contains("Subgrid aligns"), "Takeaways parsed");
    Assert(processed.Applications.Count == 1 && processed.Applications[0].Contains("subgrid"), "Applications parsed");
    Assert(processed.Recommendations.Count == 1, "Recommendations parsed");
    Assert(processed.Suggestions.Count == 1, "Suggestions parsed");
    Assert(processed.ConceptsAndClaims.Count == 1 && processed.PromptsAndCode.Count == 1, "Concepts and code parsed");
    Assert(processed.Observations.Count == 1 && processed.Resources.Count == 1 && processed.Visuals.Count == 1, "Observations, resources, and visuals parsed");
    Assert(processed.Visuals[0].Path == "C:\\ws\\visuals\\frame-1.png" && processed.Resources[0].Title == "subgrid-examples", "Nested visual file.path and resource name parsed");
});

Run("CaptureWriterProducesValidUtf8NoBomAndSha256Attachment", () =>
{
    var tempDir = Path.Combine(Path.GetTempPath(), "akb-hm-cap-" + Guid.NewGuid().ToString("N"));
    Directory.CreateDirectory(tempDir);
    try
    {
        var urlRes = AkbCaptureWriter.WriteUrlCapture(tempDir, "https://example.com/article", "Example", "My note", "Reading");
        Assert(urlRes.Saved && File.Exists(urlRes.CaptureFilePath), "URL capture written");
        var urlBytes = File.ReadAllBytes(urlRes.CaptureFilePath);
        Assert(!(urlBytes.Length >= 3 && urlBytes[0] == 0xEF && urlBytes[1] == 0xBB && urlBytes[2] == 0xBF), "No UTF-8 BOM in capture file");
        using (var doc = JsonDocument.Parse(Encoding.UTF8.GetString(urlBytes)))
        {
            Assert(doc.RootElement.GetProperty("akb_capture").GetInt32() == 1, "akb_capture == 1");
            Assert(doc.RootElement.GetProperty("client").GetString() == "hivemind-akb", "client set");
            Assert(doc.RootElement.GetProperty("source_app").GetString() == "hivemind", "source_app set");
        }

        var sampleMd = Path.Combine(tempDir, "source.md");
        File.WriteAllText(sampleMd, "# Synthetic Note\nBody text.", new UTF8Encoding(false));
        var attRes = AkbCaptureWriter.WriteAttachmentCapture(tempDir, sampleMd, "Synthetic Attachment");
        Assert(attRes.Saved && attRes.AttachmentFilePath is not null && File.Exists(attRes.AttachmentFilePath), "Attachment copied and hashed");
        using (var doc = JsonDocument.Parse(File.ReadAllText(attRes.CaptureFilePath, Encoding.UTF8)))
        {
            var sha = doc.RootElement.GetProperty("attachment").GetProperty("sha256").GetString() ?? "";
            Assert(sha.Length == 64, "SHA-256 hex digest length == 64");
        }

        var badExe = Path.Combine(tempDir, "bad.exe");
        File.WriteAllBytes(badExe, [0x4D, 0x5A]);
        var rejected = AkbCaptureWriter.WriteAttachmentCapture(tempDir, badExe);
        Assert(!rejected.Saved, "Executable attachment rejected");
    }
    finally
    {
        Directory.Delete(tempDir, recursive: true);
    }
});

if (failures.Count > 0)
{
    Console.Error.WriteLine($"FAILED ({failures.Count}):");
    foreach (var f in failures)
    {
        Console.Error.WriteLine(" - " + f);
    }
    return 1;
}

Console.WriteLine("All HiveMind.AKB pure-logic tests passed.");
return 0;
