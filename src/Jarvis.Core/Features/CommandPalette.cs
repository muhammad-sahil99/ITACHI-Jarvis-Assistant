namespace Jarvis.Core.Features;

public enum PaletteActionKind
{
    Navigate,
    Stop,
    Resume,
    Briefing,
    HealthScan,
    PhoneStart,
    PhoneStop,
    LockSetup,
    LockDisable,
}

/// <summary>K1: one entry in the command palette.</summary>
public sealed record PaletteCommand(string Id, string Title, string Hint, string Keywords, PaletteActionKind Kind, string Argument = "");

/// <summary>K1: the commands the palette offers, and the text filter behind it.</summary>
public static class CommandCatalog
{
    public static readonly IReadOnlyList<string> Sections = new[]
    {
        "Chat", "Agents", "Teams", "Terminal", "Memory", "Skills", "Connectors", "Models", "Usage", "Activity", "Hardware", "Control",
    };

    public static IReadOnlyList<PaletteCommand> All()
    {
        var list = new List<PaletteCommand>();
        foreach (string section in Sections)
            list.Add(new PaletteCommand(
                "open." + section.ToLowerInvariant(), "Open " + section, "Go to the " + section + " panel",
                "open go show view panel " + section.ToLowerInvariant() + " navigate", PaletteActionKind.Navigate, section));
        list.Add(new PaletteCommand("action.stop", "Stop all control", "A8 · halt browser, desktop and terminal now", "stop halt emergency kill a8", PaletteActionKind.Stop));
        list.Add(new PaletteCommand("action.resume", "Resume control", "A8 · continue after STOP", "resume continue a8", PaletteActionKind.Resume));
        list.Add(new PaletteCommand("briefing.morning", "Daily briefing", "K5 · machine, usage, connectors, schedules, business, meetings", "daily briefing morning summary report k5", PaletteActionKind.Briefing, "morning"));
        list.Add(new PaletteCommand("briefing.evening", "End-of-day report", "K5 · what is still open today", "end of day evening report wrap summary k5", PaletteActionKind.Briefing, "evening"));
        list.Add(new PaletteCommand("health.scan", "Run self-health scan", "K11 · check data files, connectors and skills; list fixes", "health doctor diagnose scan check fixes k11", PaletteActionKind.HealthScan));
        list.Add(new PaletteCommand("phone.start", "Start phone companion", "K10 · LAN page for notes from your phone (trusted network only)", "phone companion mobile start lan k10", PaletteActionKind.PhoneStart));
        list.Add(new PaletteCommand("phone.stop", "Stop phone companion", "K10 · close the phone page server", "phone companion mobile stop close k10", PaletteActionKind.PhoneStop));
        list.Add(new PaletteCommand("lock.setup", "Set up app lock", "H7 · password and a one-time recovery code for JARVIS start", "lock password security recovery setup app h7", PaletteActionKind.LockSetup));
        list.Add(new PaletteCommand("lock.disable", "Turn off app lock", "H7 · removes the start password after you enter it", "lock password security off disable remove h7", PaletteActionKind.LockDisable));
        return list;
    }

    /// <summary>All words in the query must appear in the title, hint, keywords or id. Empty query returns all up to the limit.</summary>
    public static IReadOnlyList<PaletteCommand> Filter(string? query, int limit = 12)
    {
        int cap = Math.Clamp(limit, 1, 50);
        var tokens = (query ?? "").Trim().ToLowerInvariant().Split(' ', StringSplitOptions.RemoveEmptyEntries);
        var result = new List<PaletteCommand>(cap);
        foreach (var command in All())
        {
            string haystack = (command.Title + " " + command.Hint + " " + command.Keywords + " " + command.Id).ToLowerInvariant();
            bool match = true;
            foreach (string token in tokens)
                if (!haystack.Contains(token, StringComparison.Ordinal)) { match = false; break; }
            if (!match) continue;
            result.Add(command);
            if (result.Count >= cap) break;
        }
        return result;
    }
}
