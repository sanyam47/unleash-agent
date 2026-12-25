// unleash_uia.cpp — Lightweight Native Windows Inspection & Click Helper for Unleash-Agent.
// Zero external dependencies; compiles cleanly with MinGW GCC 6.3+ or MSVC.
// Outputs compact JSON over stdout for sub-5ms window/control inspection & clicks.

#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif

#include <windows.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

static std::string wide_to_utf8(const wchar_t* wstr) {
    if (!wstr || !*wstr) return "";
    int needed = WideCharToMultiByte(CP_UTF8, 0, wstr, -1, NULL, 0, NULL, NULL);
    if (needed <= 1) return "";
    std::string out(needed - 1, '\0');
    WideCharToMultiByte(CP_UTF8, 0, wstr, -1, &out[0], needed, NULL, NULL);
    return out;
}

static std::string json_escape(const std::string& s) {
    std::string out;
    out.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
            case '"':  out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out += static_cast<char>(c);
                }
        }
    }
    return out;
}

static std::string get_win_text(HWND hwnd) {
    int len = GetWindowTextLengthW(hwnd);
    if (len <= 0) return "";
    std::vector<wchar_t> buf(len + 2, L'\0');
    GetWindowTextW(hwnd, &buf[0], len + 1);
    return wide_to_utf8(&buf[0]);
}

static std::string get_win_class(HWND hwnd) {
    wchar_t buf[256] = {0};
    GetClassNameW(hwnd, buf, 255);
    return wide_to_utf8(buf);
}

static BOOL CALLBACK enum_top_windows(HWND hwnd, LPARAM lParam) {
    auto* list = reinterpret_cast<std::vector<std::string>*>(lParam);
    if (!IsWindowVisible(hwnd)) return TRUE;
    std::string title = get_win_text(hwnd);
    if (title.empty()) return TRUE;
    RECT r;
    if (!GetWindowRect(hwnd, &r)) return TRUE;
    int w = r.right - r.left;
    int h = r.bottom - r.top;
    if (w < 10 || h < 10) return TRUE;
    std::string cls = get_win_class(hwnd);
    char buf[256];
    std::snprintf(
        buf, sizeof(buf),
        "{\"hwnd\":%llu,\"x\":%ld,\"y\":%ld,\"w\":%d,\"h\":%d,\"title\":\"",
        static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(hwnd)),
        r.left, r.top, w, h
    );
    std::string entry(buf);
    entry += json_escape(title) + "\",\"class\":\"" + json_escape(cls) + "\"}";
    list->push_back(entry);
    return list->size() < 80 ? TRUE : FALSE;
}

static BOOL CALLBACK enum_child_controls(HWND hwnd, LPARAM lParam) {
    auto* list = reinterpret_cast<std::vector<std::string>*>(lParam);
    if (!IsWindowVisible(hwnd)) return TRUE;
    RECT r;
    if (!GetWindowRect(hwnd, &r)) return TRUE;
    int w = r.right - r.left;
    int h = r.bottom - r.top;
    if (w < 2 || h < 2) return TRUE;
    std::string name = get_win_text(hwnd);
    std::string cls = get_win_class(hwnd);
    if (name.empty() && cls.empty()) return TRUE;
    int cx = r.left + w / 2;
    int cy = r.top + h / 2;
    int enabled = IsWindowEnabled(hwnd) ? 1 : 0;
    char buf[256];
    std::snprintf(
        buf, sizeof(buf),
        "{\"hwnd\":%llu,\"x\":%d,\"y\":%d,\"w\":%d,\"h\":%d,\"enabled\":%s,\"name\":\"",
        static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(hwnd)),
        cx, cy, w, h, enabled ? "true" : "false"
    );
    std::string entry(buf);
    entry += json_escape(name) + "\",\"class\":\"" + json_escape(cls) + "\"}";
    list->push_back(entry);
    return list->size() < 120 ? TRUE : FALSE;
}

static void print_json_array(const std::vector<std::string>& items) {
    std::putchar('[');
    for (size_t i = 0; i < items.size(); ++i) {
        if (i > 0) std::putchar(',');
        std::fputs(items[i].c_str(), stdout);
    }
    std::puts("]");
}

int main(int argc, char** argv) {
    if (argc < 2) {
        std::puts("{\"status\":\"error\",\"error\":\"usage: unleash_uia <ping|foreground|windows|children|click>\"}");
        return 1;
    }
    std::string cmd = argv[1];
    if (cmd == "ping") {
        std::puts("{\"status\":\"ok\",\"engine\":\"native_cpp\"}");
        return 0;
    }
    if (cmd == "foreground") {
        HWND hwnd = GetForegroundWindow();
        if (!hwnd) {
            std::puts("{\"hwnd\":0,\"title\":\"\",\"rect\":[0,0,0,0]}");
            return 0;
        }
        RECT r = {0, 0, 0, 0};
        GetWindowRect(hwnd, &r);
        std::string title = get_win_text(hwnd);
        std::string cls = get_win_class(hwnd);
        std::printf(
            "{\"hwnd\":%llu,\"title\":\"%s\",\"class\":\"%s\",\"rect\":[%ld,%ld,%ld,%ld]}\n",
            static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(hwnd)),
            json_escape(title).c_str(),
            json_escape(cls).c_str(),
            r.left, r.top, r.right, r.bottom
        );
        return 0;
    }
    if (cmd == "windows") {
        std::vector<std::string> list;
        EnumWindows(enum_top_windows, reinterpret_cast<LPARAM>(&list));
        print_json_array(list);
        return 0;
    }
    if (cmd == "children" && argc >= 3) {
        unsigned long long raw = std::strtoull(argv[2], NULL, 10);
        HWND target = reinterpret_cast<HWND>(static_cast<uintptr_t>(raw));
        if (!target || !IsWindow(target)) {
            std::puts("[]");
            return 0;
        }
        std::vector<std::string> list;
        EnumChildWindows(target, enum_child_controls, reinterpret_cast<LPARAM>(&list));
        print_json_array(list);
        return 0;
    }
    if (cmd == "click" && argc >= 4) {
        int x = std::atoi(argv[2]);
        int y = std::atoi(argv[3]);
        SetCursorPos(x, y);
        INPUT inputs[2];
        std::memset(inputs, 0, sizeof(inputs));
        inputs[0].type = INPUT_MOUSE;
        inputs[0].mi.dwFlags = MOUSEEVENTF_LEFTDOWN;
        inputs[1].type = INPUT_MOUSE;
        inputs[1].mi.dwFlags = MOUSEEVENTF_LEFTUP;
        UINT sent = SendInput(2, inputs, sizeof(INPUT));
        std::printf("{\"status\":\"%s\",\"x\":%d,\"y\":%d}\n", sent == 2 ? "success" : "error", x, y);
        return sent == 2 ? 0 : 1;
    }
    std::puts("{\"status\":\"error\",\"error\":\"unknown command\"}");
    return 1;
}
