using Jarvis.Core.Voice;

namespace Jarvis.Core.Tests;

/// <summary>K14: the MIC button tries local Windows speech first, then falls back to the cloud route.</summary>
public class VoiceInputFallbackTests
{
    private static string Read(params string[] parts) => File.ReadAllText(Path.Combine(new[] { TestWorkspace.RepoRoot }.Concat(parts).ToArray()));

    [Fact]
    public async Task Local_text_is_returned_first_and_cloud_is_not_touched()
    {
        var order = new List<string>();
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: () => { order.Add("local"); return Task.FromResult<(string?, string?)>(("open business", null)); },
            cloudAvailable: true,
            startCloudRecording: _ => { order.Add("cloud-start"); return (true, null); });

        Assert.Equal("local", outcome.Route);
        Assert.Equal("open business", outcome.Text);
        Assert.False(outcome.CloudRecording);
        Assert.Null(outcome.Error);
        Assert.Equal(new[] { "local" }, order);
        Assert.Equal(new[] { "local" }, outcome.Tried);
    }

    [Fact]
    public async Task Local_failure_falls_back_to_cloud_recording_after_it()
    {
        var order = new List<string>();
        string? seenLocalError = null;
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: () => { order.Add("local"); return Task.FromResult<(string?, string?)>((null, "No Windows speech recognizer for en-US is installed.")); },
            cloudAvailable: true,
            startCloudRecording: localError => { order.Add("cloud-start"); seenLocalError = localError; return (true, null); });

        Assert.Equal(new[] { "local", "cloud-start" }, order);
        Assert.Equal(new[] { "local", "cloud" }, outcome.Tried);
        Assert.Equal("cloud", outcome.Route);
        Assert.True(outcome.CloudRecording);
        Assert.Null(outcome.Text);
        Assert.Null(outcome.Error);
        Assert.Equal("No Windows speech recognizer for en-US is installed.", outcome.LocalError);
        Assert.Equal(outcome.LocalError, seenLocalError);
    }

    [Theory]
    [InlineData(null, null)]
    [InlineData("", null)]
    [InlineData("   ", null)]
    [InlineData(null, "The local Windows recognizer was not sure of the words.")]
    public async Task Empty_text_or_rejected_words_falls_back_to_cloud(string? localText, string? localError)
    {
        bool cloudCalled = false;
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: () => Task.FromResult<(string?, string?)>((localText, localError)),
            cloudAvailable: true,
            startCloudRecording: _ => { cloudCalled = true; return (true, null); });

        Assert.True(cloudCalled);
        Assert.True(outcome.CloudRecording);
        Assert.Equal("cloud", outcome.Route);
        Assert.Null(outcome.Text);
        Assert.NotNull(outcome.LocalError);
    }

    [Fact]
    public async Task Local_exception_falls_back_to_cloud()
    {
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: () => throw new InvalidOperationException("Local Windows speech could not run."),
            cloudAvailable: true,
            startCloudRecording: _ => (true, null));

        Assert.Equal("cloud", outcome.Route);
        Assert.True(outcome.CloudRecording);
        Assert.Equal("Local Windows speech could not run.", outcome.LocalError);
    }

    [Fact]
    public async Task K14_off_goes_straight_to_cloud_without_calling_local()
    {
        var order = new List<string>();
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: false,
            local: () => { order.Add("local"); return Task.FromResult<(string?, string?)>(("wrong", null)); },
            cloudAvailable: true,
            startCloudRecording: _ => { order.Add("cloud-start"); return (true, null); });

        Assert.Equal(new[] { "cloud-start" }, order);
        Assert.Equal(new[] { "cloud" }, outcome.Tried);
        Assert.True(outcome.CloudRecording);
        Assert.Equal("cloud", outcome.Route);
        Assert.Null(outcome.LocalError);
    }

    [Fact]
    public async Task Cloud_record_failure_after_local_failure_reports_the_record_error()
    {
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: () => Task.FromResult<(string?, string?)>((null, "No Windows speech recognizer for en-US is installed.")),
            cloudAvailable: true,
            startCloudRecording: _ => (false, "No recording device is ready."));

        Assert.Equal(new[] { "local", "cloud" }, outcome.Tried);
        Assert.Equal("none", outcome.Route);
        Assert.False(outcome.CloudRecording);
        Assert.Equal("No recording device is ready.", outcome.Error);
        Assert.Equal("No Windows speech recognizer for en-US is installed.", outcome.LocalError);
    }

    [Fact]
    public async Task No_cloud_and_local_failure_reports_both_facts()
    {
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: () => Task.FromResult<(string?, string?)>((null, "No Windows speech recognizer for en-US is installed.")),
            cloudAvailable: false,
            startCloudRecording: _ => throw new Xunit.Sdk.XunitException("cloud must not start when it is unavailable"));

        Assert.Equal(new[] { "local" }, outcome.Tried);
        Assert.Equal("none", outcome.Route);
        Assert.False(outcome.CloudRecording);
        Assert.Contains("No Windows speech recognizer for en-US is installed.", outcome.Error);
        Assert.Contains(VoiceInputRouter.CloudNeedsKey, outcome.Error);
        Assert.Equal("No Windows speech recognizer for en-US is installed.", outcome.LocalError);
    }

    [Fact]
    public async Task No_cloud_and_k14_off_reports_the_cloud_key_message()
    {
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: false,
            local: () => throw new Xunit.Sdk.XunitException("local must not run when K14 is off"),
            cloudAvailable: false,
            startCloudRecording: _ => throw new Xunit.Sdk.XunitException("cloud must not start when it is unavailable"));

        Assert.Empty(outcome.Tried);
        Assert.Equal("none", outcome.Route);
        Assert.Equal(VoiceInputRouter.CloudNeedsKey, outcome.Error);
        Assert.Null(outcome.LocalError);
    }

    [Fact]
    public async Task Stop_during_local_listening_cancels_and_does_not_fall_back_to_cloud()
    {
        var started = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<(string?, string?)>(TaskCreationOptions.RunContinuationsAsynchronously);
        using var cts = new CancellationTokenSource();
        bool cloudCalled = false;
        var task = VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: async () =>
            {
                started.TrySetResult(true);
                using (cts.Token.Register(() => release.TrySetCanceled()))
                    return await release.Task;
            },
            cloudAvailable: true,
            startCloudRecording: _ => { cloudCalled = true; return (true, null); },
            cancel: cts.Token);
        await started.Task;
        Assert.False(task.IsCompleted);

        cts.Cancel();
        var outcome = await task;

        Assert.True(outcome.Cancelled);
        Assert.Equal("none", outcome.Route);
        Assert.False(outcome.CloudRecording);
        Assert.False(cloudCalled);
        Assert.Equal(new[] { "local" }, outcome.Tried);
        Assert.Null(outcome.Text);
        Assert.Null(outcome.Error);
    }

    [Fact]
    public async Task Stop_when_local_throws_cancellation_stops_without_cloud_fallback()
    {
        using var cts = new CancellationTokenSource();
        cts.Cancel();
        bool cloudCalled = false;
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: () => throw new OperationCanceledException(),
            cloudAvailable: true,
            startCloudRecording: _ => { cloudCalled = true; return (true, null); },
            cancel: cts.Token);

        Assert.True(outcome.Cancelled);
        Assert.Equal("none", outcome.Route);
        Assert.False(cloudCalled);
        Assert.Empty(outcome.Tried);
        Assert.Null(outcome.Error);
    }

    [Fact]
    public async Task Stop_after_local_finished_with_text_returns_cancelled_not_text()
    {
        using var cts = new CancellationTokenSource();
        bool cloudCalled = false;
        var outcome = await VoiceInputRouter.ListenAsync(
            localEnabled: true,
            local: () => { cts.Cancel(); return Task.FromResult<(string?, string?)>(("open business", null)); },
            cloudAvailable: true,
            startCloudRecording: _ => { cloudCalled = true; return (true, null); },
            cancel: cts.Token);

        Assert.True(outcome.Cancelled);
        Assert.Equal("none", outcome.Route);
        Assert.Null(outcome.Text);
        Assert.False(cloudCalled);
    }

    [Fact]
    public void Mic_button_is_wired_to_local_first_with_cloud_fallback()
    {
        string voice = Read("src", "Jarvis.App", "VoiceController.cs");
        Assert.Contains("\"voice.listen_local\"", voice);
        Assert.Contains("\"voice.transcribe\"", voice);
        Assert.Contains("VoiceInputRouter.ListenAsync", voice);
        Assert.Contains("VoiceIo.StartRecording()", voice);
        Assert.Contains("LocalSpeech", voice);
        Assert.Contains("CancelListening()", voice);
        Assert.Contains("IsLocalListening", voice);
        Assert.Contains("voice.listen_local\", new Dictionary<string, object?> { [\"seconds\"] = 8 }, TimeSpan.FromSeconds(60), ct)", voice);
        string chat = Read("src", "Jarvis.App", "Views", "ChatView.cs");
        Assert.Contains("_voice.ListenAsync()", chat);
        Assert.Contains("outcome.CloudRecording", chat);
        Assert.Contains("_voice.IsLocalListening", chat);
        Assert.Contains("_voice.CancelListening()", chat);
        Assert.Contains("STOP", chat);
        Assert.Contains("outcome.Cancelled", chat);
        Assert.DoesNotContain("_voice.StartListening()", chat);
    }
}
