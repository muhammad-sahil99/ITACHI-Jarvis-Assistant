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
    public void Mic_button_is_wired_to_local_first_with_cloud_fallback()
    {
        string voice = Read("src", "Jarvis.App", "VoiceController.cs");
        Assert.Contains("\"voice.listen_local\"", voice);
        Assert.Contains("\"voice.transcribe\"", voice);
        Assert.Contains("VoiceInputRouter.ListenAsync", voice);
        Assert.Contains("VoiceIo.StartRecording()", voice);
        Assert.Contains("LocalSpeech", voice);
        string chat = Read("src", "Jarvis.App", "Views", "ChatView.cs");
        Assert.Contains("_voice.ListenAsync()", chat);
        Assert.Contains("outcome.CloudRecording", chat);
        Assert.DoesNotContain("_voice.StartListening()", chat);
    }
}
