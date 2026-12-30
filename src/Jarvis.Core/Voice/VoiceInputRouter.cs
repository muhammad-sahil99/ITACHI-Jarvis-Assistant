namespace Jarvis.Core.Voice;

/// <summary>Result of one MIC press: which route ran, the text, or why it failed.</summary>
public sealed class VoiceInputOutcome
{
    /// <summary>"local" (Windows recognizer), "cloud" (cloud recording started) or "none".</summary>
    public string Route { get; init; } = VoiceInputRouter.NoRoute;
    public string? Text { get; init; }
    public string? Error { get; init; }
    /// <summary>Why the local Windows recognizer was skipped or failed, when it was tried.</summary>
    public string? LocalError { get; init; }
    /// <summary>True when the cloud route started recording; the user presses STOP to transcribe.</summary>
    public bool CloudRecording { get; init; }
    /// <summary>True when the user pressed STOP while the local recognizer was listening; no cloud fallback ran.</summary>
    public bool Cancelled { get; init; }
    /// <summary>Routes that were attempted, in order.</summary>
    public IReadOnlyList<string> Tried { get; init; } = Array.Empty<string>();
}

/// <summary>
/// K14: the MIC button order. Try the local Windows recognizer first (no key, no upload).
/// When K14 is off, or the local recognizer is missing or fails, fall back to the cloud
/// route: start recording when cloud speech is available, otherwise report an error.
/// </summary>
public static class VoiceInputRouter
{
    public const string LocalRoute = "local";
    public const string CloudRoute = "cloud";
    public const string NoRoute = "none";
    public const string CloudNeedsKey = "Speech-to-text needs an OpenAI key in Models.";

    public static async Task<VoiceInputOutcome> ListenAsync(
        bool localEnabled,
        Func<Task<(string? Text, string? Error)>> local,
        bool cloudAvailable,
        Func<string?, (bool Started, string? Error)> startCloudRecording,
        CancellationToken cancel = default)
    {
        var tried = new List<string>();
        string? localError = null;
        if (cancel.IsCancellationRequested)
            return new VoiceInputOutcome { Route = NoRoute, Cancelled = true, Tried = tried };
        if (localEnabled)
        {
            tried.Add(LocalRoute);
            try
            {
                var (text, error) = await local();
                // STOP pressed while local was listening: stop here, never fall back to cloud.
                if (cancel.IsCancellationRequested)
                    return new VoiceInputOutcome { Route = NoRoute, Cancelled = true, Tried = tried };
                string clean = (text ?? "").Trim();
                if (clean.Length > 0)
                    return new VoiceInputOutcome { Route = LocalRoute, Text = clean, Tried = tried };
                localError = string.IsNullOrWhiteSpace(error) ? "The local recognizer returned no text." : error;
            }
            catch (OperationCanceledException) when (cancel.IsCancellationRequested)
            {
                return new VoiceInputOutcome { Route = NoRoute, Cancelled = true, Tried = tried };
            }
            catch (Exception e)
            {
                localError = string.IsNullOrWhiteSpace(e.Message) ? "Local Windows speech failed." : e.Message;
            }
        }
        if (cloudAvailable)
        {
            tried.Add(CloudRoute);
            var (started, recordError) = startCloudRecording(localError);
            if (started)
                return new VoiceInputOutcome { Route = CloudRoute, CloudRecording = true, LocalError = localError, Tried = tried };
            return new VoiceInputOutcome
            {
                Route = NoRoute, LocalError = localError, Tried = tried,
                Error = string.IsNullOrWhiteSpace(recordError) ? "The microphone could not start recording." : recordError,
            };
        }
        string message = localError is null ? CloudNeedsKey : $"{localError} {CloudNeedsKey}";
        return new VoiceInputOutcome { Route = NoRoute, Error = message, LocalError = localError, Tried = tried };
    }
}
