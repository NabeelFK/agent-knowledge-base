using System.Text.Json;

namespace HiveMind.AKB;

/// <summary>
/// Read-only DTOs parsed from AKB's documented versioned CLI JSON outputs.
/// Kept completely decoupled from WPF so they remain independently testable.
/// </summary>
public sealed record AkbCliResult(
    int ExitCode,
    string Stdout,
    string Stderr,
    bool TimedOut,
    string? ErrorMessage)
{
    public bool Succeeded => !TimedOut && ExitCode == 0 && string.IsNullOrEmpty(ErrorMessage);
}

public sealed record AkbTraySnapshot(
    string MonitorState,
    bool MonitorRunning,
    bool MonitorPaused,
    string ActiveStage,
    string TelegramState,
    string TelegramLabel,
    bool TelegramEnabled,
    bool UnattendedExternalEnabled,
    int UnattendedUsedToday,
    int UnattendedDailyLimit,
    int UnattendedRemainingToday,
    bool UnattendedDailyLimitReached,
    bool UnattendedFailureLimitReached,
    string UnattendedNotice,
    int QueueTotal,
    int QueueActive,
    int QueueEligibleNow,
    int QueueReconciliationRequired,
    bool StartupInstalled);

public sealed record AkbWorkspaceStats(
    int TotalSources,
    int TotalKnowledge,
    int TotalResources,
    int TotalVisuals,
    string IndexStatus);

public sealed record AkbSearchHit(
    string SourceId,
    string Title,
    string Category,
    string Platform,
    string Status,
    string Relevance,
    string SavedOn,
    string Snippet,
    IReadOnlyList<string> Tags);

public sealed record AkbSearchPage(
    string Mode,
    int Total,
    int Offset,
    int Returned,
    int? NextOffset,
    IReadOnlyList<AkbSearchHit> Results);

public sealed record AkbKnowledgeDetail(
    string SourceId,
    string Title,
    string Category,
    string Platform,
    string SourceType,
    string Creator,
    string Url,
    string SavedOn,
    string Status,
    string Relevance,
    string ReviewStatus,
    IReadOnlyList<string> Tags,
    string ImportedKind,
    string ImportedDescription,
    string ImportedFilename,
    string ImportedText,
    string ImportedFilePath,
    string SummaryText,
    IReadOnlyList<string> Takeaways,
    IReadOnlyList<string> Applications,
    IReadOnlyList<string> Recommendations,
    IReadOnlyList<string> Suggestions,
    IReadOnlyList<string> ConceptsAndClaims,
    IReadOnlyList<string> PromptsAndCode,
    IReadOnlyList<string> Observations,
    IReadOnlyList<AkbResourceItem> Resources,
    IReadOnlyList<AkbVisualItem> Visuals,
    IReadOnlyList<string> EvidenceExcerpts,
    IReadOnlyList<string> Limitations);

public sealed record AkbVisualItem(
    string Id,
    string Label,
    string Status,
    string Path,
    string Caption);

public sealed record AkbCollectionItem(
    string Id,
    string Name,
    string Description,
    int SourceCount,
    int KnowledgeCount,
    int ResourceCount);

public sealed record AkbResourceItem(
    string Id,
    string Title,
    string Kind,
    string Status,
    string SourceId,
    string Location);

public sealed record AkbJobItem(
    string Id,
    string SourceId,
    string JobType,
    string State,
    int Priority,
    int Attempts,
    int MaxAttempts,
    string BlockedReason,
    string LastErrorCode,
    string LastErrorSummary,
    string UpdatedAt);

public sealed record AkbProviderSummary(
    string Mode,
    string Fallback,
    bool RequiresOllama,
    bool AllowExternal,
    bool AllowExternalImages,
    bool AllowUnattendedExternal,
    int UnattendedDailyLimit,
    IReadOnlyDictionary<string, string> OperationProviders,
    IReadOnlyDictionary<string, string> OperationModels,
    IReadOnlyList<string> RuntimeNotes);

public sealed record AkbPermissionsSummary(
    bool FileExists,
    bool Valid,
    bool Enabled,
    string Profile,
    bool ProfileOutdated,
    IReadOnlyList<string> Permissions,
    string PolicyFile);

public sealed record AkbAgentStatusItem(
    string Client,
    string Scope,
    bool Installed,
    bool Managed,
    bool SkillExists,
    bool McpEntryExists,
    string ExplicitControl);

public sealed record AkbDetectedAgent(
    string Client,
    string DisplayName,
    bool Detected,
    string Executable,
    string Version);

public sealed record AkbCaptureStatus(
    bool Configured,
    string Directory,
    bool Available,
    bool MonitorActive);

public static class AkbJsonParsers
{
    public static string? ExtractCliError(string stdout, string stderr)
    {
        if (!string.IsNullOrWhiteSpace(stdout))
        {
            try
            {
                using var doc = JsonDocument.Parse(stdout);
                if (doc.RootElement.TryGetProperty("error", out var err))
                {
                    var code = GetString(err, "code");
                    var msg = GetString(err, "message");
                    if (!string.IsNullOrWhiteSpace(msg))
                    {
                        return string.IsNullOrWhiteSpace(code) ? msg : $"{msg} ({code})";
                    }
                }
            }
            catch
            {
                // Fall back to stderr text.
            }
        }

        if (!string.IsNullOrWhiteSpace(stderr))
        {
            return stderr.Trim();
        }

        return null;
    }

    public static AkbTraySnapshot ParseTrayStatus(string json)
    {
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var monitor = GetObject(root, "monitor");
        var telegram = GetObject(root, "telegram");
        var ext = GetObject(root, "unattended_external");
        var queue = GetObject(root, "queue");
        var startup = GetObject(root, "startup");

        return new AkbTraySnapshot(
            MonitorState: GetString(monitor, "state", "stopped"),
            MonitorRunning: GetBool(monitor, "running"),
            MonitorPaused: GetBool(monitor, "paused"),
            ActiveStage: GetString(monitor, "active_stage"),
            TelegramState: GetString(telegram, "state", "disabled"),
            TelegramLabel: GetString(telegram, "label", "Disabled"),
            TelegramEnabled: GetBool(telegram, "enabled"),
            UnattendedExternalEnabled: GetBool(ext, "enabled"),
            UnattendedUsedToday: GetInt(ext, "requests_used_today"),
            UnattendedDailyLimit: GetInt(ext, "daily_request_limit", 50),
            UnattendedRemainingToday: GetInt(ext, "requests_remaining_today", 50),
            UnattendedDailyLimitReached: GetBool(ext, "daily_limit_reached"),
            UnattendedFailureLimitReached: GetBool(ext, "failure_limit_reached"),
            UnattendedNotice: GetString(
                ext,
                "notice",
                "Daily request allowance bounds dispatch count only and is not a guaranteed monetary spending limit."),
            QueueTotal: GetInt(queue, "total"),
            QueueActive: GetInt(queue, "active"),
            QueueEligibleNow: GetInt(queue, "eligible_now"),
            QueueReconciliationRequired: GetInt(queue, "reconciliation_required"),
            StartupInstalled: GetBool(startup, "installed"));
    }

    public static AkbWorkspaceStats ParseStats(string json)
    {
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var sources = GetObject(root, "sources");
        var knowledge = GetObject(root, "knowledge");
        var resources = GetObject(root, "resources");
        var visuals = GetObject(root, "visuals");
        var index = GetObject(root, "index");

        return new AkbWorkspaceStats(
            TotalSources: GetInt(sources, "total"),
            TotalKnowledge: GetInt(knowledge, "total"),
            TotalResources: GetInt(resources, "total"),
            TotalVisuals: GetInt(visuals, "total"),
            IndexStatus: GetString(index, "state", GetBool(index, "exists") ? "ready" : "not_built"));
    }

    public static IReadOnlyList<AkbSearchHit> ParseSearchResults(string json)
        => ParseSearchPage(json).Results;

    public static AkbSearchPage ParseSearchPage(string json)
    {
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var results = new List<AkbSearchHit>();
        if (root.TryGetProperty("results", out var arr) && arr.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in arr.EnumerateArray())
            {
                var matchObj = GetObject(item, "match");
                var snippet = GetString(
                    item,
                    "snippet",
                    GetString(matchObj, "excerpt", GetString(item, "summary")));
                results.Add(new AkbSearchHit(
                    SourceId: GetString(item, "source_id", GetString(item, "id")),
                    Title: GetString(item, "title", "(Untitled)"),
                    Category: GetString(item, "category", "general"),
                    Platform: GetString(item, "platform", "manual"),
                    Status: GetString(item, "status"),
                    Relevance: GetString(item, "relevance"),
                    SavedOn: GetString(item, "saved_on"),
                    Snippet: snippet,
                    Tags: GetStringList(item, "tags")));
            }
        }

        var pageObj = GetObject(root, "page");
        int? nextOffset = null;
        if (pageObj.ValueKind == JsonValueKind.Object
            && pageObj.TryGetProperty("next_offset", out var nextProp)
            && nextProp.ValueKind == JsonValueKind.Number
            && nextProp.TryGetInt32(out var nextVal))
        {
            nextOffset = nextVal;
        }

        return new AkbSearchPage(
            Mode: GetString(root, "mode", "browse"),
            Total: GetInt(pageObj, "total", results.Count),
            Offset: GetInt(pageObj, "offset"),
            Returned: GetInt(pageObj, "returned", results.Count),
            NextOffset: nextOffset,
            Results: results);
    }

    public static AkbKnowledgeDetail ParseKnowledgeDetail(string knowledgeJson, string? evidenceJson)
    {
        using var doc = JsonDocument.Parse(knowledgeJson);
        var root = doc.RootElement;
        var knowledge = GetObject(root, "knowledge");
        var synthesis = GetObject(knowledge, "synthesis");
        if (synthesis.ValueKind != JsonValueKind.Object)
        {
            synthesis = GetObject(root, "synthesis");
        }
        var imported = GetObject(root, "imported");
        var importedFile = GetObject(imported, "file");

        var importedText = GetString(imported, "text");
        var importedDescription = GetString(imported, "description");
        var importedFilename = GetString(imported, "filename");
        var importedKind = GetString(imported, "kind");
        var importedFilePath = GetString(importedFile, "state") == "available"
            ? GetString(importedFile, "path")
            : string.Empty;

        // Summary: prefer synthesis.overview (object {text, evidence} or string), plus knowledge.summary statements.
        var summaryLines = new List<string>();
        if (synthesis.ValueKind == JsonValueKind.Object && synthesis.TryGetProperty("overview", out var overviewEl))
        {
            if (overviewEl.ValueKind == JsonValueKind.Object)
            {
                var ovText = FormatCitedEntry(overviewEl);
                if (!string.IsNullOrWhiteSpace(ovText)) summaryLines.Add(ovText);
            }
            else if (overviewEl.ValueKind == JsonValueKind.String)
            {
                var ovText = overviewEl.GetString();
                if (!string.IsNullOrWhiteSpace(ovText)) summaryLines.Add(ovText);
            }
        }
        if (knowledge.ValueKind == JsonValueKind.Object && knowledge.TryGetProperty("summary", out var sumEl))
        {
            CollectTextItems(sumEl, summaryLines);
        }

        // Key takeaways (synthesis.takeaways / synthesis.key_takeaways / knowledge.key_points)
        var takeaways = new List<string>();
        if (synthesis.ValueKind == JsonValueKind.Object)
        {
            if (synthesis.TryGetProperty("takeaways", out var tw)) CollectTextItems(tw, takeaways);
            if (synthesis.TryGetProperty("key_takeaways", out var kt)) CollectTextItems(kt, takeaways);
        }
        if (knowledge.ValueKind == JsonValueKind.Object && knowledge.TryGetProperty("key_points", out var kp))
        {
            CollectTextItems(kp, takeaways);
        }

        // Applications (synthesis.applications / knowledge.actionable_steps)
        var applications = new List<string>();
        if (synthesis.ValueKind == JsonValueKind.Object && synthesis.TryGetProperty("applications", out var appEl))
        {
            CollectTextItems(appEl, applications);
        }
        if (knowledge.ValueKind == JsonValueKind.Object && knowledge.TryGetProperty("actionable_steps", out var stEl))
        {
            CollectTextItems(stEl, applications);
        }

        // Recommendations (knowledge.recommendations)
        var recommendations = new List<string>();
        if (knowledge.ValueKind == JsonValueKind.Object && knowledge.TryGetProperty("recommendations", out var recEl))
        {
            CollectTextItems(recEl, recommendations);
        }

        // Suggestions from AKB (synthesis.suggestions — distinct from source statements)
        var suggestions = new List<string>();
        if (synthesis.ValueKind == JsonValueKind.Object && synthesis.TryGetProperty("suggestions", out var sugEl))
        {
            CollectTextItems(sugEl, suggestions);
        }

        // Concepts, claims, and technical items
        var conceptsAndClaims = new List<string>();
        if (knowledge.ValueKind == JsonValueKind.Object)
        {
            foreach (var field in new[] { "concepts", "claims", "technical_list" })
            {
                if (knowledge.TryGetProperty(field, out var arrEl))
                {
                    CollectTextItems(arrEl, conceptsAndClaims);
                }
            }
        }

        // Prompts, code, and screen text
        var promptsAndCode = new List<string>();
        if (knowledge.ValueKind == JsonValueKind.Object)
        {
            foreach (var (field, tag) in new[] { ("prompts", "Prompt"), ("code", "Code"), ("screen_text", "Screen text") })
            {
                if (knowledge.TryGetProperty(field, out var arrEl))
                {
                    var items = new List<string>();
                    CollectTextItems(arrEl, items);
                    foreach (var line in items)
                    {
                        promptsAndCode.Add($"{tag}: {line}");
                    }
                }
            }
        }

        // Visual observations (unverified frame descriptions)
        var observations = new List<string>();
        if (root.TryGetProperty("observations", out var obsArr) && obsArr.ValueKind == JsonValueKind.Array)
        {
            foreach (var obs in obsArr.EnumerateArray())
            {
                var text = GetString(obs, "text");
                if (!string.IsNullOrWhiteSpace(text))
                {
                    var frame = GetString(obs, "frame_id");
                    observations.Add(string.IsNullOrWhiteSpace(frame) ? text : $"[{frame}] {text}");
                }
            }
        }

        // Linked resources & retained visuals directly from akb get
        var resources = ParseResourceArray(root);
        var visuals = ParseVisualArray(root);

        // Limitations
        var limitations = new List<string>();
        if (root.TryGetProperty("limitations", out var limArr) && limArr.ValueKind == JsonValueKind.Array)
        {
            foreach (var lim in limArr.EnumerateArray())
            {
                var msg = GetString(lim, "message");
                if (!string.IsNullOrWhiteSpace(msg)) limitations.Add(msg);
            }
        }

        // Supporting evidence from akb evidence --json (items at root.items; legacy fallback root.evidence.items)
        var evidenceExcerpts = new List<string>();
        if (!string.IsNullOrWhiteSpace(evidenceJson))
        {
            try
            {
                using var evDoc = JsonDocument.Parse(evidenceJson);
                var evRoot = evDoc.RootElement;
                JsonElement evItems = default;
                if (evRoot.TryGetProperty("items", out var rootItems) && rootItems.ValueKind == JsonValueKind.Array)
                {
                    evItems = rootItems;
                }
                else
                {
                    var evObj = GetObject(evRoot, "evidence");
                    if (evObj.ValueKind == JsonValueKind.Object
                        && evObj.TryGetProperty("items", out var nestedItems)
                        && nestedItems.ValueKind == JsonValueKind.Array)
                    {
                        evItems = nestedItems;
                    }
                }

                if (evItems.ValueKind == JsonValueKind.Array)
                {
                    foreach (var ev in evItems.EnumerateArray())
                    {
                        var evId = GetString(ev, "evidence_id", GetString(ev, "id", GetString(ev, "key")));
                        var origin = GetString(ev, "origin", GetString(ev, "kind", "evidence"));
                        var text = GetString(ev, "raw", GetString(ev, "normalized", GetString(ev, "text", GetString(ev, "quote"))));
                        if (!string.IsNullOrWhiteSpace(text))
                        {
                            var prefix = string.IsNullOrWhiteSpace(evId) ? $"[{origin}] " : $"[{evId} · {origin}] ";
                            evidenceExcerpts.Add(prefix + Truncate(text, 600));
                        }
                    }
                }
            }
            catch
            {
                // Evidence is optional when viewing a knowledge note.
            }
        }

        return new AkbKnowledgeDetail(
            SourceId: GetString(root, "source_id"),
            Title: GetString(root, "title", "(Untitled)"),
            Category: GetString(root, "category", "general"),
            Platform: GetString(root, "platform", "manual"),
            SourceType: GetString(root, "source_type"),
            Creator: GetString(root, "creator"),
            Url: GetString(root, "url"),
            SavedOn: GetString(root, "saved_on"),
            Status: GetString(root, "status"),
            Relevance: GetString(root, "relevance"),
            ReviewStatus: GetString(root, "review_status"),
            Tags: GetStringList(root, "tags"),
            ImportedKind: importedKind,
            ImportedDescription: importedDescription,
            ImportedFilename: importedFilename,
            ImportedText: importedText,
            ImportedFilePath: importedFilePath,
            SummaryText: string.Join(Environment.NewLine + Environment.NewLine, summaryLines),
            Takeaways: takeaways,
            Applications: applications,
            Recommendations: recommendations,
            Suggestions: suggestions,
            ConceptsAndClaims: conceptsAndClaims,
            PromptsAndCode: promptsAndCode,
            Observations: observations,
            Resources: resources,
            Visuals: visuals,
            EvidenceExcerpts: evidenceExcerpts,
            Limitations: limitations);
    }

    public static IReadOnlyList<AkbVisualItem> ParseVisuals(string json)
    {
        using var doc = JsonDocument.Parse(json);
        return ParseVisualArray(doc.RootElement);
    }

    private static IReadOnlyList<AkbVisualItem> ParseVisualArray(JsonElement root)
    {
        var list = new List<AkbVisualItem>();
        if (root.ValueKind != JsonValueKind.Object
            || !root.TryGetProperty("visuals", out var arr)
            || arr.ValueKind != JsonValueKind.Array)
        {
            return list;
        }

        foreach (var item in arr.EnumerateArray())
        {
            var fileObj = GetObject(item, "file");
            var path = GetString(fileObj, "path", GetString(item, "path"));
            var fileState = GetString(fileObj, "state");
            if (!string.IsNullOrWhiteSpace(fileState) && fileState != "available")
            {
                path = string.Empty;
            }
            var frameId = GetString(item, "frame_id");
            var label = GetString(item, "label", !string.IsNullOrWhiteSpace(frameId) ? frameId : GetString(item, "kind", "Frame"));
            var status = GetString(item, "review", GetString(item, "status", "retained"));
            list.Add(new AkbVisualItem(
                Id: GetString(item, "visual_id", GetString(item, "id")),
                Label: label,
                Status: status,
                Path: path,
                Caption: GetString(item, "description", GetString(item, "caption"))));
        }

        return list;
    }

    public static IReadOnlyList<AkbCollectionItem> ParseCollections(string json)
    {
        using var doc = JsonDocument.Parse(json);
        var list = new List<AkbCollectionItem>();
        if (!doc.RootElement.TryGetProperty("collections", out var arr) || arr.ValueKind != JsonValueKind.Array)
        {
            return list;
        }

        foreach (var item in arr.EnumerateArray())
        {
            list.Add(new AkbCollectionItem(
                Id: GetString(item, "id"),
                Name: GetString(item, "name"),
                Description: GetString(item, "description"),
                SourceCount: GetInt(item, "source_count"),
                KnowledgeCount: GetInt(item, "knowledge_count"),
                ResourceCount: GetInt(item, "resource_count")));
        }

        return list;
    }

    public static IReadOnlyList<AkbResourceItem> ParseResources(string json)
    {
        using var doc = JsonDocument.Parse(json);
        return ParseResourceArray(doc.RootElement);
    }

    private static IReadOnlyList<AkbResourceItem> ParseResourceArray(JsonElement root)
    {
        var list = new List<AkbResourceItem>();
        if (root.ValueKind != JsonValueKind.Object
            || !root.TryGetProperty("resources", out var arr)
            || arr.ValueKind != JsonValueKind.Array)
        {
            return list;
        }

        foreach (var item in arr.EnumerateArray())
        {
            var sourceIds = GetStringList(item, "source_ids");
            var firstSource = sourceIds.Count > 0 ? sourceIds[0] : GetString(item, "source_id");
            list.Add(new AkbResourceItem(
                Id: GetString(item, "resource_id", GetString(item, "id")),
                Title: GetString(item, "name", GetString(item, "title", "(Resource)")),
                Kind: GetString(item, "type", GetString(item, "kind", "resource")),
                Status: GetString(item, "content", GetString(item, "availability", GetString(item, "status"))),
                SourceId: firstSource,
                Location: GetString(item, "url", GetString(item, "location"))));
        }

        return list;
    }

    public static IReadOnlyList<AkbJobItem> ParseJobs(string json)
    {
        using var doc = JsonDocument.Parse(json);
        var list = new List<AkbJobItem>();
        if (!doc.RootElement.TryGetProperty("jobs", out var arr) || arr.ValueKind != JsonValueKind.Array)
        {
            return list;
        }

        foreach (var item in arr.EnumerateArray())
        {
            list.Add(new AkbJobItem(
                Id: GetString(item, "id"),
                SourceId: GetString(item, "source_id"),
                JobType: GetString(item, "job_type", "extract"),
                State: GetString(item, "state"),
                Priority: GetInt(item, "priority", 50),
                Attempts: GetInt(item, "attempts"),
                MaxAttempts: GetInt(item, "max_attempts", 3),
                BlockedReason: GetString(item, "blocked_reason"),
                LastErrorCode: GetString(item, "last_error_code"),
                LastErrorSummary: GetString(item, "last_error_summary"),
                UpdatedAt: GetString(item, "updated_at")));
        }

        return list;
    }

    public static AkbProviderSummary ParseProviders(string statusJson, string? runtimeJson)
    {
        using var doc = JsonDocument.Parse(statusJson);
        var root = doc.RootElement;
        var modeObj = GetObject(root, "intelligence_mode");
        var extAuth = GetObject(root, "external_authorization");
        var opsObj = GetObject(modeObj, "operations");
        var modelsObj = GetObject(root, "models");

        var opProviders = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (opsObj.ValueKind == JsonValueKind.Object)
        {
            foreach (var prop in opsObj.EnumerateObject())
            {
                opProviders[prop.Name] = prop.Value.GetString() ?? "";
            }
        }

        var opModels = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (modelsObj.ValueKind == JsonValueKind.Object)
        {
            foreach (var prop in modelsObj.EnumerateObject())
            {
                opModels[prop.Name] = prop.Value.ValueKind == JsonValueKind.String
                    ? prop.Value.GetString() ?? ""
                    : prop.Value.ToString();
            }
        }

        var runtimeNotes = new List<string>();
        if (!string.IsNullOrWhiteSpace(runtimeJson))
        {
            try
            {
                using var rtDoc = JsonDocument.Parse(runtimeJson);
                if (rtDoc.RootElement.TryGetProperty("states", out var states)
                    && states.ValueKind == JsonValueKind.Array)
                {
                    foreach (var st in states.EnumerateArray())
                    {
                        var pid = GetString(st, "provider_id");
                        var avail = GetString(st, "availability");
                        var cool = GetString(st, "cooldown_until");
                        var line = string.IsNullOrWhiteSpace(cool)
                            ? $"{pid}: {avail}"
                            : $"{pid}: {avail} (cooldown until {cool})";
                        runtimeNotes.Add(line);
                    }
                }
            }
            catch
            {
                // Runtime notes are supplementary.
            }
        }

        return new AkbProviderSummary(
            Mode: GetString(modeObj, "mode", "fully_local"),
            Fallback: GetString(modeObj, "fallback", "none"),
            RequiresOllama: GetBool(modeObj, "requires_ollama", true),
            AllowExternal: GetBool(extAuth, "allow_external"),
            AllowExternalImages: GetBool(extAuth, "allow_external_images"),
            AllowUnattendedExternal: GetBool(extAuth, "allow_unattended_external"),
            UnattendedDailyLimit: GetInt(extAuth, "unattended_max_requests_per_day", 50),
            OperationProviders: opProviders,
            OperationModels: opModels,
            RuntimeNotes: runtimeNotes);
    }

    public static AkbPermissionsSummary ParsePermissions(string json)
    {
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var policy = GetObject(root, "policy");
        return new AkbPermissionsSummary(
            FileExists: GetBool(root, "file_exists"),
            Valid: GetBool(root, "valid"),
            Enabled: GetBool(root, "enabled"),
            Profile: GetString(policy, "profile", "disabled"),
            ProfileOutdated: GetBool(root, "profile_outdated"),
            Permissions: GetStringList(policy, "permissions"),
            PolicyFile: GetString(root, "file"));
    }

    public static AkbAgentStatusItem ParseAgentStatus(string json, string fallbackClient)
    {
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        return new AkbAgentStatusItem(
            Client: GetString(root, "client", fallbackClient),
            Scope: GetString(root, "scope", "user"),
            Installed: GetBool(root, "installed"),
            Managed: GetBool(root, "managed"),
            SkillExists: GetBool(root, "skill_exists"),
            McpEntryExists: GetBool(root, "mcp_entry_exists"),
            ExplicitControl: GetString(root, "explicit_invocation_control"));
    }

    public static IReadOnlyDictionary<string, AkbDetectedAgent> ParseDetectedAgents(string json)
    {
        var map = new Dictionary<string, AkbDetectedAgent>(StringComparer.OrdinalIgnoreCase);
        using var doc = JsonDocument.Parse(json);
        if (!doc.RootElement.TryGetProperty("clients", out var arr) || arr.ValueKind != JsonValueKind.Array)
        {
            return map;
        }

        foreach (var item in arr.EnumerateArray())
        {
            var id = GetString(item, "client");
            if (string.IsNullOrWhiteSpace(id))
            {
                continue;
            }
            map[id] = new AkbDetectedAgent(
                Client: id,
                DisplayName: GetString(item, "display_name", id),
                Detected: GetBool(item, "detected"),
                Executable: GetString(item, "executable"),
                Version: GetString(item, "version"));
        }

        return map;
    }

    public static AkbCaptureStatus ParseCaptureStatus(string json)
    {
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        return new AkbCaptureStatus(
            Configured: GetBool(root, "configured"),
            Directory: GetString(root, "directory"),
            Available: GetBool(root, "available"),
            MonitorActive: GetBool(root, "monitor_active"));
    }

    public static string FormatDashboardRunStateJson(bool isRunning, bool isChanging, bool canToggle)
        => JsonSerializer.Serialize(new
        {
            version = 1,
            isRunning,
            isChanging,
            canToggle,
        });

    public static string FormatDashboardActionResultJson(bool success, string? message)
    {
        var bounded = string.IsNullOrWhiteSpace(message)
            ? null
            : Truncate(message.Trim(), 155);
        return JsonSerializer.Serialize(new
        {
            version = 1,
            success,
            message = bounded,
        });
    }

    private static string FormatCitedEntry(JsonElement entry)
    {
        var text = GetString(entry, "display", GetString(entry, "text", GetString(entry, "quote")));
        if (string.IsNullOrWhiteSpace(text))
        {
            return string.Empty;
        }

        var keys = GetStringList(entry, "evidence");
        if (keys.Count == 0)
        {
            var singleKey = GetString(entry, "evidence_id");
            if (!string.IsNullOrWhiteSpace(singleKey))
            {
                keys = [singleKey];
            }
        }
        return keys.Count > 0 ? $"{text} [{string.Join(", ", keys)}]" : text;
    }

    private static void CollectTextItems(JsonElement element, List<string> target)
    {
        if (element.ValueKind == JsonValueKind.String)
        {
            var s = element.GetString();
            if (!string.IsNullOrWhiteSpace(s))
            {
                target.Add(s);
            }
            return;
        }

        if (element.ValueKind != JsonValueKind.Array)
        {
            return;
        }

        foreach (var entry in element.EnumerateArray())
        {
            if (entry.ValueKind == JsonValueKind.String)
            {
                var s = entry.GetString();
                if (!string.IsNullOrWhiteSpace(s))
                {
                    target.Add(s);
                }
            }
            else if (entry.ValueKind == JsonValueKind.Object)
            {
                var text = FormatCitedEntry(entry);
                if (!string.IsNullOrWhiteSpace(text))
                {
                    target.Add(text);
                }
            }
        }
    }

    private static JsonElement GetObject(JsonElement element, string name)
        => element.ValueKind == JsonValueKind.Object && element.TryGetProperty(name, out var prop)
            ? prop
            : default;

    private static string GetString(JsonElement element, string name, string fallback = "")
    {
        if (element.ValueKind == JsonValueKind.Object
            && element.TryGetProperty(name, out var prop)
            && prop.ValueKind == JsonValueKind.String)
        {
            return prop.GetString() ?? fallback;
        }
        return fallback;
    }

    private static bool GetBool(JsonElement element, string name, bool fallback = false)
    {
        if (element.ValueKind == JsonValueKind.Object
            && element.TryGetProperty(name, out var prop)
            && (prop.ValueKind == JsonValueKind.True || prop.ValueKind == JsonValueKind.False))
        {
            return prop.GetBoolean();
        }
        return fallback;
    }

    private static int GetInt(JsonElement element, string name, int fallback = 0)
    {
        if (element.ValueKind == JsonValueKind.Object
            && element.TryGetProperty(name, out var prop)
            && prop.ValueKind == JsonValueKind.Number
            && prop.TryGetInt32(out var val))
        {
            return val;
        }
        return fallback;
    }

    private static IReadOnlyList<string> GetStringList(JsonElement element, string name)
    {
        var list = new List<string>();
        if (element.ValueKind == JsonValueKind.Object
            && element.TryGetProperty(name, out var prop)
            && prop.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in prop.EnumerateArray())
            {
                if (item.ValueKind == JsonValueKind.String)
                {
                    var s = item.GetString();
                    if (!string.IsNullOrWhiteSpace(s))
                    {
                        list.Add(s);
                    }
                }
            }
        }
        return list;
    }

    private static string Truncate(string text, int maxChars)
        => text.Length <= maxChars ? text : text[..(maxChars - 3)] + "...";
}
