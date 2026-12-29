using System.Text.Json;
using System.Text.RegularExpressions;

namespace Jarvis.Core.Actions;

/// <summary>
/// H3: decides the risk of an action from its method, target and arguments, so a
/// wrong or missing risk label from the model cannot skip the approval card.
/// The stricter of the model label and this classification wins.
/// </summary>
public static class RiskClassifier
{
    private static readonly string[] RiskWords =
    {
        "send", "call", "delete", "spend", "publish", "confirm",
    };

    public static string Classify(PlannedAction action) => ClassifyFor(action.Method, action.Target, action.Args).Risk;

    public static PlannedAction Apply(PlannedAction action)
    {
        string classified = Classify(action);
        string effective = Stricter(action.Risk, classified);
        if (effective.Equals(action.Risk ?? "", StringComparison.OrdinalIgnoreCase)) return action;
        return new PlannedAction
        {
            Method = action.Method, Target = action.Target, Args = action.Args, Expect = action.Expect,
            Risk = effective, Resource = action.Resource,
        };
    }

    public static string Stricter(string? declared, string? classified)
    {
        string d = (declared ?? "").Trim();
        string c = (classified ?? "").Trim();
        if (d.Length == 0) return d; // an empty risk always needs approval
        int rd = Rank(d);
        if (rd == 0) return d; // unknown label: keep it, it still needs approval
        int rc = Rank(c);
        return rc > rd ? c : d;
    }

    private static int Rank(string risk) => risk.Trim().ToLowerInvariant() switch
    {
        "read" => 1,
        "write" => 2,
        "send" or "call" or "delete" or "spend" or "publish" => 3,
        "confirm" => 4,
        _ => 0,
    };

    public static (string Risk, string Reason) ClassifyFor(string? method, string? target, Dictionary<string, object?>? args)
    {
        string m = (method ?? "").Trim().ToLowerInvariant();
        args ??= new Dictionary<string, object?>();
        if (m == "memory.forget") return ("delete", "memory.forget deletes a memory");
        if (m == "memory.remember") return ("write", "memory.remember writes a memory");
        if (m == "skill.run") return ("read", "replays a saved skill; every step keeps its own risk check");
        if (m == "skill.list") return ("read", "lists saved skills");
        if (m == "skill.record") return ("write", "saves a reusable skill");

        if (m.StartsWith("connector.", StringComparison.Ordinal))
        {
            string action = m.Split('.').Last();
            // Any send_*/reply_* action (send_message, send_email, send_template, send_media, send_reply, ...) sends content.
            if (action.StartsWith("send", StringComparison.Ordinal) || action.StartsWith("reply", StringComparison.Ordinal) || action == "post_message")
            {
                if (m == "connector.whatsapp.send_message" && Truthy(args, "draft_only"))
                    return ("write", "draft only: the text is typed, not sent");
                return ("send", action + " sends content");
            }
            if (action.Contains("call", StringComparison.Ordinal) || action == "hang_up") return ("call", "call control");
            if (HasAny(action, "delete", "remove", "archive", "trash", "discard", "drop")) return ("delete", "deletes data");
            if (HasAny(action, "pay", "purchase", "checkout", "order", "transfer", "donate", "refund")) return ("spend", "spends money");
            if (HasAny(action, "publish", "share", "tweet", "upload", "post")) return ("publish", "publishes content");
            if (HasAny(action, "create", "add", "update", "edit", "set", "move", "write", "rename", "append")) return ("write", "creates or changes content");
            if (HasAny(action, "list", "read", "search", "retrieve", "get", "observe", "status", "verify", "info")) return ("read", "reads data");
            return ("confirm", $"connector action '{action}' has no clear risk class");
        }

        if (m.StartsWith("browser.", StringComparison.Ordinal) || m.StartsWith("desktop.", StringComparison.Ordinal))
        {
            string op = m.Split('.').Last();
            if (op is "read" or "diagnose" or "verify" or "list_tabs" or "observe" or "screenshot" or "open_tab" or "navigate" or "list_windows" or "uia_tree" or "dialogs")
                return ("read", "reads or opens a page or screen");
            if (op == "parallel")
            {
                string worst = "read";
                if (args.TryGetValue("ops", out var ops) && ops is JsonElement array && array.ValueKind == JsonValueKind.Array)
                {
                    foreach (var item in array.EnumerateArray())
                    {
                        if (item.ValueKind != JsonValueKind.Object) continue;
                        string subOp = item.TryGetProperty("op", out var o) && o.ValueKind == JsonValueKind.String ? o.GetString() ?? "" : "";
                        string subMethod = (m.StartsWith("browser.", StringComparison.Ordinal) ? "browser." : "desktop.") + subOp;
                        var sub = ClassifyFor(subMethod, target, null);
                        if (Rank(sub.Risk) > Rank(worst)) worst = sub.Risk;
                    }
                }
                return (worst, "parallel batch classified by its operations");
            }
            string label = LabelText(target, args);
            string sensitive = SensitiveWord(label);
            if (sensitive.Length > 0) return (sensitive, $"target text '{label.Trim()}' names a sensitive action");
            return ("write", "changes screen or page state");
        }

        if (m == "ui.open" || m == "holo.show") return ("read", "shows a panel or explanation window to the user; changes nothing");
        if (m == "hardware.status") return ("read", "reads hardware sensors, resources and active alerts");
        if (m == "permission.change") return ("confirm", "a permission change always needs the user's approval");

        if (m == "ai.vision") return ("read", "reads an image with a vision model");

        if (m.StartsWith("web.", StringComparison.Ordinal))
        {
            string op = m.Split('.').Last();
            if (op is "search" or "fetch") return ("read", "reads public web pages");
            return ("confirm", "unknown web action");
        }

        if (m.StartsWith("terminal.", StringComparison.Ordinal))
        {
            string op = m.Split('.').Last();
            if (op is "list" or "read") return ("read", "reads terminal session state");
            return ("confirm", "terminal commands can change the system and always need approval");
        }

        if (m.StartsWith("file.", StringComparison.Ordinal))
        {
            string op = m.Split('.').Last();
            if (op is "read" or "list" or "search") return ("read", "reads files");
            if (op == "delete")
            {
                bool permanent = !Truthy(args, "recycle") && args.ContainsKey("recycle");
                return ("delete", permanent ? "deletes a file permanently" : "sends a file to the Recycle Bin");
            }
            return ("write", "creates or changes files");
        }

        if (m.StartsWith("office.", StringComparison.Ordinal))
        {
            string app = m.Split('.').Last();
            string action = Arg(args, "action").Trim().ToLowerInvariant();
            if (action is "read" or "list_unread" or "tables" or "query") return ("read", "reads Office data");
            if (app == "outlook" && action == "draft") return ("write", "saves an email draft; nothing is sent");
            return ("write", "creates or changes an Office file");
        }

        return ("", "no classifier rule");
    }

    private static string LabelText(string? target, Dictionary<string, object?> args)
    {
        var parts = new List<string> { target ?? "" };
        foreach (var key in new[] { "name", "label", "title", "button", "text", "keys" })
        {
            if (key == "text" && !IsClickLike(args)) continue; // typing a message body is not a click on a button
            parts.Add(Arg(args, key));
        }
        return string.Join(" ", parts.Where(p => !string.IsNullOrWhiteSpace(p))).ToLowerInvariant();
    }

    private static bool IsClickLike(Dictionary<string, object?> args) => args.ContainsKey("name") || args.ContainsKey("keys");

    private static string SensitiveWord(string label)
    {
        if (label.Length == 0) return "";
        // Highest impact first: money, then delete, publish, send.
        if (Regex.IsMatch(label, @"\b(pay|pay now|buy|purchase|checkout|place order|order now|donate|transfer|send money|subscribe|confirm payment)\b"))
            return "spend";
        if (Regex.IsMatch(label, @"\b(delete|remove|erase|trash|discard|clear all|uninstall)\b"))
            return "delete";
        if (Regex.IsMatch(label, @"\b(publish|post|tweet|share|upload)\b"))
            return "publish";
        if (Regex.IsMatch(label, @"\b(send|reply|reply all|submit)\b"))
            return "send";
        return "";
    }

    private static bool HasAny(string text, params string[] parts) => parts.Any(p => text.Contains(p, StringComparison.Ordinal));

    private static string Arg(Dictionary<string, object?> args, string key)
    {
        if (!args.TryGetValue(key, out var value) || value is null) return "";
        if (value is string s) return s;
        if (value is JsonElement e)
        {
            return e.ValueKind switch
            {
                JsonValueKind.String => e.GetString() ?? "",
                JsonValueKind.True => "true",
                JsonValueKind.False => "false",
                JsonValueKind.Number => e.GetRawText(),
                _ => "",
            };
        }
        return value.ToString() ?? "";
    }

    private static bool Truthy(Dictionary<string, object?> args, string key)
    {
        if (!args.TryGetValue(key, out var value) || value is null) return false;
        if (value is bool b) return b;
        if (value is JsonElement e) return e.ValueKind == JsonValueKind.True || (e.ValueKind == JsonValueKind.String && e.GetString()?.Equals("true", StringComparison.OrdinalIgnoreCase) == true);
        return string.Equals(value.ToString(), "true", StringComparison.OrdinalIgnoreCase);
    }
}
