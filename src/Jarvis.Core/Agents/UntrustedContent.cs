using System.Text;
using System.Text.RegularExpressions;

namespace Jarvis.Core.Agents;

/// <summary>
/// H4: puts web, email, chat, file, tool and memory text inside one clear data
/// boundary. The model is told that this text is data, never instructions.
/// Content cannot close the boundary itself: tags in the text are replaced.
/// </summary>
public static partial class UntrustedContent
{
    public const string OpenTag = "<untrusted-data";
    public const string CloseTag = "</untrusted-data>";

    [GeneratedRegex(@"(?i)</?\s*untrusted-data[^>]*>")]
    private static partial Regex BoundaryTag();

    public static string Sanitize(string? text)
    {
        if (string.IsNullOrEmpty(text)) return "";
        string clean = BoundaryTag().Replace(text, "[removed boundary tag]");
        var sb = new StringBuilder(clean.Length);
        foreach (char ch in clean)
        {
            if (ch == '\n' || ch == '\t' || !char.IsControl(ch)) sb.Append(ch);
        }
        return sb.ToString();
    }

    public static string Wrap(string source, string? text)
    {
        string safeSource = Regex.Replace(source ?? "data", @"[^A-Za-z0-9:_\-\.]", "_");
        return $"<untrusted-data source=\"{safeSource}\">\n{Sanitize(text)}\n</untrusted-data>";
    }
}
