using Jarvis.Core.Voice;

namespace Jarvis.Core.Tests;

/// <summary>F1: replies are spoken sentence by sentence, and playback waits for the real end.</summary>
public class SpeechChunkTests
{
    private static string Read(params string[] parts) => File.ReadAllText(Path.Combine(new[] { TestWorkspace.RepoRoot }.Concat(parts).ToArray()));

    // ---------- ReplySpeech.Split ----------

    [Fact]
    public void Split_returns_one_chunk_per_sentence()
    {
        var chunks = ReplySpeech.Split("Hello world. How are you? I am fine!");
        Assert.Equal(new[] { "Hello world.", "How are you?", "I am fine!" }, chunks);
    }

    [Fact]
    public void Short_fragments_join_the_next_sentence()
    {
        var chunks = ReplySpeech.Split("OK. The report is ready.");
        Assert.Equal(new[] { "OK. The report is ready." }, chunks);
    }

    [Fact]
    public void Decimals_abbreviations_and_dotted_forms_are_not_sentence_ends()
    {
        var chunks = ReplySpeech.Split("Pi is 3.14 today. Dr. Smith met Mr. Jones at 5 p.m. today.");
        Assert.Equal(new[] { "Pi is 3.14 today.", "Dr. Smith met Mr. Jones at 5 p.m. today." }, chunks);
    }

    [Fact]
    public void Closing_quotes_stay_with_their_sentence()
    {
        var chunks = ReplySpeech.Split("He said \"Stop.\" Then he left.");
        Assert.Equal(new[] { "He said \"Stop.\"", "Then he left." }, chunks);
    }

    [Fact]
    public void Markdown_marks_and_code_fences_are_not_spoken()
    {
        var chunks = ReplySpeech.Split("**Done.**\n\n```csharp\nvar x = 1;\n```\n- Next item.");
        string all = string.Join(" | ", chunks);
        Assert.Contains("Done.", all);
        Assert.Contains("Next item.", all);
        Assert.DoesNotContain("var x", all);
        Assert.DoesNotContain("**", all);
        Assert.DoesNotContain("`", all);
    }

    [Fact]
    public void Long_sentences_split_at_boundaries_and_keep_every_word()
    {
        string text = string.Join(" ", Enumerable.Repeat("word", 120)) + ".";
        var chunks = ReplySpeech.Split(text, maxChars: 120);
        Assert.True(chunks.Count > 1);
        Assert.All(chunks, c => Assert.True(c.Length <= 120, c.Length + " chars: " + c));
        Assert.Equal(text, string.Join(" ", chunks));
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("   \r\n\t ")]
    [InlineData("```\nonly code\n```")]
    public void Empty_text_gives_no_chunks(string? text)
    {
        Assert.Empty(ReplySpeech.Split(text));
    }

    // ---------- ChunkSpeechRunner ----------

    [Fact]
    public async Task Runner_plays_every_chunk_and_synthesizes_the_next_while_one_plays()
    {
        var events = new List<string>();
        string? error = await ChunkSpeechRunner.RunAsync(
            new[] { "One.", "Two.", "Three." },
            synthesize: (chunk, _) => { events.Add("synth:" + chunk); return Task.FromResult(new SpeechAudio("/tmp/" + chunk + ".mp3", null)); },
            playToEnd: (path, _) => { events.Add("play:" + path); return Task.FromResult<string?>(null); });

        Assert.Null(error);
        Assert.Equal(new[]
        {
            "synth:One.", "synth:Two.", "play:/tmp/One..mp3",
            "synth:Three.", "play:/tmp/Two..mp3",
            "play:/tmp/Three..mp3",
        }, events);
    }

    [Fact]
    public async Task Runner_returns_the_synthesis_error_and_stops()
    {
        var played = new List<string>();
        string? error = await ChunkSpeechRunner.RunAsync(
            new[] { "One.", "Two." },
            synthesize: (chunk, _) => Task.FromResult(chunk == "Two."
                ? new SpeechAudio(null, "The voice provider is down.")
                : new SpeechAudio("/tmp/one.mp3", null)),
            playToEnd: (path, _) => { played.Add(path); return Task.FromResult<string?>(null); });

        Assert.Equal("The voice provider is down.", error);
        Assert.Equal(new[] { "/tmp/one.mp3" }, played);
    }

    [Fact]
    public async Task Runner_reports_a_provider_exception_as_error_text()
    {
        string? error = await ChunkSpeechRunner.RunAsync(
            new[] { "One." },
            synthesize: (_, _) => throw new InvalidOperationException("bridge closed"),
            playToEnd: (_, _) => Task.FromResult<string?>(null));

        Assert.Equal("bridge closed", error);
    }

    [Fact]
    public async Task Runner_returns_a_playback_error_and_does_not_play_later_chunks()
    {
        var played = new List<string>();
        string? error = await ChunkSpeechRunner.RunAsync(
            new[] { "One.", "Two." },
            synthesize: (chunk, _) => Task.FromResult(new SpeechAudio("/tmp/" + chunk + ".mp3", null)),
            playToEnd: (path, _) => { played.Add(path); return Task.FromResult<string?>(path.Contains("One") ? "Audio command failed." : null); });

        Assert.Equal("Audio command failed.", error);
        Assert.Equal(new[] { "/tmp/One..mp3" }, played);
    }

    [Fact]
    public async Task Runner_stops_when_cancelled_during_playback()
    {
        using var cts = new CancellationTokenSource();
        var played = new List<string>();
        string? error = await ChunkSpeechRunner.RunAsync(
            new[] { "One.", "Two." },
            synthesize: (chunk, _) => Task.FromResult(new SpeechAudio("/tmp/" + chunk + ".mp3", null)),
            playToEnd: (path, _) => { played.Add(path); cts.Cancel(); return Task.FromResult<string?>(null); },
            cancel: cts.Token);

        Assert.Null(error);
        Assert.Equal(new[] { "/tmp/One..mp3" }, played);
    }

    [Fact]
    public async Task Runner_returns_null_for_empty_chunks()
    {
        bool called = false;
        string? error = await ChunkSpeechRunner.RunAsync(
            Array.Empty<string>(),
            synthesize: (_, _) => { called = true; return Task.FromResult(new SpeechAudio("/tmp/a.mp3", null)); },
            playToEnd: (_, _) => Task.FromResult<string?>(null));

        Assert.Null(error);
        Assert.False(called);
    }

    // ---------- App wiring ----------

    [Fact]
    public void Reply_speech_is_wired_to_chunks_and_real_playback_end()
    {
        string voice = Read("src", "Jarvis.App", "VoiceController.cs");
        Assert.Contains("ReplySpeech.Split", voice);
        Assert.Contains("ChunkSpeechRunner.RunAsync", voice);
        Assert.Contains("VoiceIo.WaitForPlaybackEndAsync", voice);
        Assert.Contains("\"voice.speak\"", voice);
        Assert.DoesNotContain("text.Length / 14", voice);
        string io = Read("src", "Jarvis.App", "Ui", "VoiceIo.cs");
        Assert.Contains("\"status \" + PlayAlias + \" mode\"", io);
        Assert.Contains("WaitForPlaybackEndAsync", io);
        string chat = Read("src", "Jarvis.App", "Views", "ChatView.cs");
        Assert.Contains("_voice.SpeakAsync", chat);
    }
}
