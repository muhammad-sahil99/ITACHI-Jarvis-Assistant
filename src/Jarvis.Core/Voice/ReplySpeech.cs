using System.Text.RegularExpressions;

namespace Jarvis.Core.Voice;

/// <summary>
/// F1: split a reply into short spoken sentences. Each sentence goes to neural TTS on
/// its own, so speech starts after the first sentence instead of the whole reply.
/// Markdown marks and code fences are not spoken.
/// </summary>
public static class ReplySpeech
{
    public const int DefaultMaxChars = 240;
    /// <summary>A fragment shorter than this joins the next sentence so TTS sounds natural.</summary>
    public const int ShortFragmentChars = 12;

    private static readonly HashSet<string> Abbreviations = new(StringComparer.OrdinalIgnoreCase)
    {
        "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "fig", "no", "approx",
        "p.m", "a.m", "u.s", "u.k", "inc", "ltd", "co", "dept", "est",
    };

    public static IReadOnlyList<string> Split(string? text, int maxChars = DefaultMaxChars)
    {
        var chunks = new List<string>();
        if (string.IsNullOrWhiteSpace(text)) return chunks;
        if (maxChars < 40) maxChars = DefaultMaxChars;
        foreach (string line in Clean(text).Split('\n'))
        {
            if (line.Length == 0) continue;
            foreach (string sentence in SplitSentences(line))
            {
                foreach (string part in Limit(sentence, maxChars)) Add(chunks, part, maxChars);
            }
        }
        return chunks;
    }

    /// <summary>Remove markdown marks and code fences; keep the words that should be heard.</summary>
    private static string Clean(string text)
    {
        string s = text.Replace("\r\n", "\n").Replace('\r', '\n').Replace('\t', ' ');
        var lines = new List<string>();
        bool inFence = false;
        foreach (string raw in s.Split('\n'))
        {
            string line = raw.Trim();
            if (line.StartsWith("```") || line.StartsWith("~~~")) { inFence = !inFence; continue; }
            if (inFence) continue;
            line = Regex.Replace(line, @"^\s{0,3}(#{1,6}|[-*+]|\d+[.)])\s+", "");
            line = line.Replace("**", "").Replace("__", "").Replace("`", "");
            line = Regex.Replace(line, @"\s+", " ").Trim();
            if (line.Length > 0) lines.Add(line);
        }
        return string.Join("\n", lines);
    }

    private static IEnumerable<string> SplitSentences(string line)
    {
        var results = new List<string>();
        int start = 0;
        for (int i = 0; i < line.Length; i++)
        {
            char ch = line[i];
            if (ch is not ('.' or '!' or '?' or '…')) continue;
            int j = i + 1;
            // Keep "...", "?!" and closing quotes or brackets with the sentence.
            while (j < line.Length && line[j] is '.' or '!' or '?' or '…' or '"' or '\'' or '\u201d' or '\u2019' or ')' or ']') j++;
            if (j < line.Length && !char.IsWhiteSpace(line[j])) continue;
            if (ch == '.' && j == i + 1 && !EndsSentenceDot(line, i)) continue;
            string piece = line[start..j].Trim();
            if (piece.Length > 0) results.Add(piece);
            start = j;
            i = j - 1;
        }
        if (start < line.Length)
        {
            string tail = line[start..].Trim();
            if (tail.Length > 0) results.Add(tail);
        }
        return results;
    }

    private static bool EndsSentenceDot(string line, int dot)
    {
        int begin = dot;
        while (begin > 0 && !char.IsWhiteSpace(line[begin - 1]) && line[begin - 1] is not ('"' or '\'' or '(' or '[') && dot - begin < 12) begin--;
        string word = line[begin..dot].Trim('"', '\'', '(', '[', '\u201c', '\u201d');
        if (word.Length == 0) return true;
        if (word.Length == 1 && char.IsUpper(word[0])) return false; // an initial, like "J. Smith"
        string key = word.ToLowerInvariant();
        if (Abbreviations.Contains(key)) return false;
        // Dotted short forms like "e.g." or "p.m." are not sentence ends.
        if (key.Contains('.') && key.All(c => c == '.' || char.IsLetter(c))) return false;
        return true;
    }

    private static IEnumerable<string> Limit(string sentence, int maxChars)
    {
        if (sentence.Length <= maxChars) { yield return sentence; yield break; }
        int start = 0;
        while (sentence.Length - start > maxChars)
        {
            int cut = -1;
            for (int i = start + maxChars; i > start + maxChars / 2; i--)
            {
                if (sentence[i - 1] is ',' or ';' or ':' or '–' or '—' && sentence[i] == ' ') { cut = i; break; }
            }
            if (cut < 0)
            {
                int space = sentence.LastIndexOf(' ', start + maxChars);
                cut = space > start + maxChars / 2 ? space + 1 : start + maxChars;
            }
            string piece = sentence[start..cut].Trim();
            if (piece.Length > 0) yield return piece;
            start = cut;
            while (start < sentence.Length && sentence[start] == ' ') start++;
        }
        string rest = sentence[start..].Trim();
        if (rest.Length > 0) yield return rest;
    }

    private static void Add(List<string> chunks, string part, int maxChars)
    {
        if (part.Length == 0) return;
        if (chunks.Count > 0)
        {
            string last = chunks[^1];
            if (last.Length < ShortFragmentChars && last.Length + 1 + part.Length <= maxChars)
            {
                chunks[^1] = last + " " + part;
                return;
            }
        }
        chunks.Add(part);
    }
}
