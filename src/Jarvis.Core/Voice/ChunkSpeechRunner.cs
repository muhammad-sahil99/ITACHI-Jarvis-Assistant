namespace Jarvis.Core.Voice;

/// <summary>One synthesized spoken chunk: a file path, or the error that stopped it.</summary>
public sealed record SpeechAudio(string? Path, string? Error);

/// <summary>
/// F1: play a reply one sentence at a time. The next sentence is synthesized while the
/// current one plays. Playback waits for the real end of the clip, not a guessed time.
/// </summary>
public static class ChunkSpeechRunner
{
    /// <summary>
    /// Run all chunks in order. Returns null when every chunk played or the run was
    /// cancelled; returns an error text when a chunk failed to synthesize or play.
    /// </summary>
    public static async Task<string?> RunAsync(
        IReadOnlyList<string> chunks,
        Func<string, CancellationToken, Task<SpeechAudio>> synthesize,
        Func<string, CancellationToken, Task<string?>> playToEnd,
        CancellationToken cancel = default)
    {
        if (chunks.Count == 0 || cancel.IsCancellationRequested) return null;

        // Keep the caller's context (the WinForms UI thread) so MCI audio calls stay on one thread.
        async Task<SpeechAudio> SafeSynthesize(string chunk)
        {
            try
            {
                return await synthesize(chunk, cancel).ConfigureAwait(true) ?? new SpeechAudio(null, "The voice provider returned no audio file.");
            }
            catch (OperationCanceledException) when (cancel.IsCancellationRequested)
            {
                return new SpeechAudio(null, null);
            }
            catch (Exception e)
            {
                return new SpeechAudio(null, string.IsNullOrWhiteSpace(e.Message) ? "The voice provider failed." : e.Message);
            }
        }

        Task<SpeechAudio>? next = SafeSynthesize(chunks[0]);
        for (int i = 0; i < chunks.Count; i++)
        {
            SpeechAudio audio = await next!.ConfigureAwait(true);
            next = null;
            if (cancel.IsCancellationRequested) return null;
            if (!string.IsNullOrWhiteSpace(audio.Error)) return audio.Error;
            if (string.IsNullOrWhiteSpace(audio.Path)) return "The voice provider returned no audio file.";

            // Start the next sentence now, so it is ready when this clip ends.
            if (i + 1 < chunks.Count) next = SafeSynthesize(chunks[i + 1]);

            string? error;
            try
            {
                error = await playToEnd(audio.Path!, cancel).ConfigureAwait(true);
            }
            catch (OperationCanceledException) when (cancel.IsCancellationRequested)
            {
                return null;
            }
            if (cancel.IsCancellationRequested) return null;
            if (!string.IsNullOrWhiteSpace(error)) return error;
        }
        return null;
    }
}
