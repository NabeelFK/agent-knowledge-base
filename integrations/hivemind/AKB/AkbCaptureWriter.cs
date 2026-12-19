using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace HiveMind.AKB;

/// <summary>
/// Writes explicit, repeat-safe AKB capture files (akb_capture: 1) to the owner's configured
/// local capture folder following docs/capture.md — never touching AKB internals directly.
/// </summary>
public sealed record AkbCaptureWriteResult(
    bool Saved,
    string CaptureId,
    string CaptureFilePath,
    string? AttachmentFilePath,
    string Message);

public static class AkbCaptureWriter
{
    public const int MaxAttachmentBytes = 10 * 1024 * 1024;
    private static readonly HashSet<string> AllowedAttachmentExtensions = new(StringComparer.OrdinalIgnoreCase)
    {
        ".png", ".jpg", ".jpeg", ".webp", ".txt", ".md", ".markdown"
    };

    private static readonly JsonSerializerOptions SerializerOptions = new()
    {
        WriteIndented = true,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
    };

    public static AkbCaptureWriteResult WriteUrlCapture(
        string captureDirectory,
        string url,
        string? title = null,
        string? note = null,
        string? collection = null,
        string? captureId = null)
    {
        var trimmedUrl = (url ?? string.Empty).Trim();
        if (string.IsNullOrWhiteSpace(trimmedUrl))
        {
            return new AkbCaptureWriteResult(false, string.Empty, string.Empty, null, "URL is required.");
        }

        return WriteEnvelope(captureDirectory, captureId, url: trimmedUrl, text: null, attachmentFile: null, title, note, collection);
    }

    public static AkbCaptureWriteResult WriteTextCapture(
        string captureDirectory,
        string text,
        string? title = null,
        string? note = null,
        string? collection = null,
        string? captureId = null)
    {
        if (string.IsNullOrWhiteSpace(text))
        {
            return new AkbCaptureWriteResult(false, string.Empty, string.Empty, null, "Text content is required.");
        }

        return WriteEnvelope(captureDirectory, captureId, url: null, text: text, attachmentFile: null, title, note, collection);
    }

    public static AkbCaptureWriteResult WriteAttachmentCapture(
        string captureDirectory,
        string sourceFilePath,
        string? title = null,
        string? note = null,
        string? collection = null,
        string? captureId = null)
    {
        var trimmedPath = (sourceFilePath ?? string.Empty).Trim();
        if (string.IsNullOrWhiteSpace(trimmedPath) || !File.Exists(trimmedPath))
        {
            return new AkbCaptureWriteResult(false, string.Empty, string.Empty, null, "Select an existing local file.");
        }

        var ext = Path.GetExtension(trimmedPath).ToLowerInvariant();
        if (!AllowedAttachmentExtensions.Contains(ext))
        {
            return new AkbCaptureWriteResult(
                false,
                string.Empty,
                string.Empty,
                null,
                $"Unsupported attachment type '{ext}'. Allowed: .png, .jpg, .jpeg, .webp, .txt, .md, .markdown.");
        }

        var info = new FileInfo(trimmedPath);
        if (info.Length <= 0 || info.Length > MaxAttachmentBytes)
        {
            return new AkbCaptureWriteResult(
                false,
                string.Empty,
                string.Empty,
                null,
                "Attachment must be non-empty and at most 10 MiB.");
        }

        return WriteEnvelope(captureDirectory, captureId, url: null, text: null, attachmentFile: trimmedPath, title, note, collection);
    }

    private static AkbCaptureWriteResult WriteEnvelope(
        string captureDirectory,
        string? explicitId,
        string? url,
        string? text,
        string? attachmentFile,
        string? title,
        string? note,
        string? collection)
    {
        var dir = (captureDirectory ?? string.Empty).Trim();
        if (string.IsNullOrWhiteSpace(dir) || !Directory.Exists(dir))
        {
            return new AkbCaptureWriteResult(
                false,
                string.Empty,
                string.Empty,
                null,
                "Capture folder is not configured or does not exist. Create it first in AKB settings.");
        }

        var id = string.IsNullOrWhiteSpace(explicitId) ? Guid.NewGuid().ToString("D") : explicitId.Trim();
        string? writtenAttachmentPath = null;
        CaptureAttachment? attachmentPayload = null;

        try
        {
            if (attachmentFile is not null)
            {
                var ext = Path.GetExtension(attachmentFile).ToLowerInvariant();
                var targetName = id + ext;
                var targetAttachment = Path.Combine(dir, targetName);
                var tmpAttachment = targetAttachment + ".tmp";

                byte[] hashBytes;
                using (var src = File.OpenRead(attachmentFile))
                using (var dst = File.Create(tmpAttachment))
                using (var sha = IncrementalHash.CreateHash(HashAlgorithmName.SHA256))
                {
                    var buffer = new byte[81920];
                    int read;
                    while ((read = src.Read(buffer, 0, buffer.Length)) > 0)
                    {
                        dst.Write(buffer, 0, read);
                        sha.AppendData(buffer, 0, read);
                    }
                    hashBytes = sha.GetHashAndReset();
                }

                File.Move(tmpAttachment, targetAttachment, overwrite: true);
                writtenAttachmentPath = targetAttachment;
                attachmentPayload = new CaptureAttachment
                {
                    File = targetName,
                    Sha256 = Convert.ToHexString(hashBytes).ToLowerInvariant(),
                };
            }

            var envelope = new CaptureEnvelope
            {
                AkbCapture = 1,
                Id = id,
                CreatedAt = DateTimeOffset.UtcNow.ToString("yyyy-MM-ddTHH:mm:ss+00:00"),
                Url = url,
                Text = text,
                Attachment = attachmentPayload,
                Title = CleanOptional(title, 200),
                Note = CleanOptional(note, 1000),
                Collection = CleanOptional(collection, 100),
                Client = "hivemind-akb",
                SourceApp = "hivemind",
            };

            var captureFile = Path.Combine(dir, $"{id}.akb.json");
            var tmpCapture = captureFile + ".tmp";
            var utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
            var json = JsonSerializer.Serialize(envelope, SerializerOptions);
            File.WriteAllText(tmpCapture, json, utf8NoBom);
            File.Move(tmpCapture, captureFile, overwrite: true);

            return new AkbCaptureWriteResult(
                Saved: true,
                CaptureId: id,
                CaptureFilePath: captureFile,
                AttachmentFilePath: writtenAttachmentPath,
                Message: $"Saved capture '{id}' to AKB capture folder (run AKB monitor or 'akb capture scan' to collect).");
        }
        catch (Exception ex)
        {
            return new AkbCaptureWriteResult(
                Saved: false,
                CaptureId: id,
                CaptureFilePath: string.Empty,
                AttachmentFilePath: writtenAttachmentPath,
                Message: $"Could not write capture file: {ex.Message}");
        }
    }

    private static string? CleanOptional(string? value, int maxLen)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return null;
        }
        var trimmed = value.Trim();
        return trimmed.Length <= maxLen ? trimmed : trimmed[..maxLen];
    }

    private sealed class CaptureEnvelope
    {
        [JsonPropertyName("akb_capture")]
        public int AkbCapture { get; init; }

        [JsonPropertyName("id")]
        public string Id { get; init; } = string.Empty;

        [JsonPropertyName("created_at")]
        public string CreatedAt { get; init; } = string.Empty;

        [JsonPropertyName("url")]
        public string? Url { get; init; }

        [JsonPropertyName("text")]
        public string? Text { get; init; }

        [JsonPropertyName("attachment")]
        public CaptureAttachment? Attachment { get; init; }

        [JsonPropertyName("title")]
        public string? Title { get; init; }

        [JsonPropertyName("note")]
        public string? Note { get; init; }

        [JsonPropertyName("collection")]
        public string? Collection { get; init; }

        [JsonPropertyName("client")]
        public string Client { get; init; } = string.Empty;

        [JsonPropertyName("source_app")]
        public string SourceApp { get; init; } = string.Empty;
    }

    private sealed class CaptureAttachment
    {
        [JsonPropertyName("file")]
        public string File { get; init; } = string.Empty;

        [JsonPropertyName("sha256")]
        public string Sha256 { get; init; } = string.Empty;
    }
}
