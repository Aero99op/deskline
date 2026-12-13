// OpenDesk Phase 2 Zero-Copy GPU Native Media Sidecar (C++20 / D3D11 / DXGI / Media Foundation)
// Pipeline: IDXGIOutputDuplication (or GPU VRAM surface) -> ID3D11VideoProcessor (BGRA->NV12 + Scale)
//           -> IMFDXGIDeviceManager + MFCreateDXGISurfaceBuffer (Zero CPU Copy)
//           -> Hardware MFT (NVENC / QuickSync / AMF) -> Local Loopback TCP ("ODAU") + JSON-RPC

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <wrl/client.h>
#include <d3d11.h>
#include <d3d11_1.h>
#include <dxgi1_2.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mftransform.h>
#include <mferror.h>
#include <strmif.h>
#include <codecapi.h>
#include <timeapi.h>
#include <psapi.h>
#include <propvarutil.h>
#include "nvEncodeAPI.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <iostream>
#include <memory>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

using Microsoft::WRL::ComPtr;

namespace {

// FOURCC helper GUID matching MFVideoFormat_Base
GUID MakeVideoSubtypeGuid(uint32_t fourcc) {
    return GUID{ fourcc, 0x0000, 0x0010, { 0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71 } };
}

constexpr uint32_t FCC_AV01 = 0x31305641; // 'AV01'

std::string WideToUtf8(const wchar_t* wstr) {
    if (!wstr || !*wstr) return {};
    int len = WideCharToMultiByte(CP_UTF8, 0, wstr, -1, nullptr, 0, nullptr, nullptr);
    if (len <= 1) return {};
    std::string out(static_cast<size_t>(len - 1), '\0');
    WideCharToMultiByte(CP_UTF8, 0, wstr, -1, out.data(), len, nullptr, nullptr);
    return out;
}

std::string JsonEscape(const std::string& s) {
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
                    out.push_back(static_cast<char>(c));
                }
        }
    }
    return out;
}

std::string ToLowerAscii(std::string s) {
    for (char& ch : s) {
        if (ch >= 'A' && ch <= 'Z') ch = static_cast<char>(ch - 'A' + 'a');
    }
    return s;
}

// Minimal, deterministic flat JSON field extractor for stdin JSON-RPC commands
std::string JsonGetString(const std::string& json, const std::string& key, const std::string& def = "") {
    std::string pat = "\"" + key + "\"";
    size_t pos = json.find(pat);
    if (pos == std::string::npos) return def;
    pos = json.find(':', pos + pat.size());
    if (pos == std::string::npos) return def;
    pos = json.find_first_not_of(" \t\r\n", pos + 1);
    if (pos == std::string::npos || json[pos] != '"') return def;
    size_t end = pos + 1;
    std::string val;
    while (end < json.size()) {
        char c = json[end++];
        if (c == '\\' && end < json.size()) {
            char n = json[end++];
            val.push_back(n);
        } else if (c == '"') {
            return val;
        } else {
            val.push_back(c);
        }
    }
    return def;
}

int JsonGetInt(const std::string& json, const std::string& key, int def) {
    std::string pat = "\"" + key + "\"";
    size_t pos = json.find(pat);
    if (pos == std::string::npos) return def;
    pos = json.find(':', pos + pat.size());
    if (pos == std::string::npos) return def;
    pos = json.find_first_not_of(" \t\r\n", pos + 1);
    if (pos == std::string::npos) return def;
    char* endp = nullptr;
    long v = std::strtol(json.c_str() + pos, &endp, 10);
    if (endp == json.c_str() + pos) return def;
    return static_cast<int>(v);
}

bool JsonGetBool(const std::string& json, const std::string& key, bool def) {
    std::string pat = "\"" + key + "\"";
    size_t pos = json.find(pat);
    if (pos == std::string::npos) return def;
    pos = json.find(':', pos + pat.size());
    if (pos == std::string::npos) return def;
    pos = json.find_first_not_of(" \t\r\n", pos + 1);
    if (pos == std::string::npos) return def;
    if (json.compare(pos, 4, "true") == 0) return true;
    if (json.compare(pos, 5, "false") == 0) return false;
    return def;
}

double GetWorkingSetMb() {
    PROCESS_MEMORY_COUNTERS_EX pmc{};
    pmc.cb = sizeof(pmc);
    if (GetProcessMemoryInfo(GetCurrentProcess(), reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&pmc), sizeof(pmc))) {
        return static_cast<double>(pmc.WorkingSetSize) / (1024.0 * 1024.0);
    }
    return 0.0;
}

double GetProcessCpuSec() {
    FILETIME ftCreate{}, ftExit{}, ftKernel{}, ftUser{};
    if (!GetProcessTimes(GetCurrentProcess(), &ftCreate, &ftExit, &ftKernel, &ftUser)) return 0.0;
    ULARGE_INTEGER k{}, u{};
    k.LowPart = ftKernel.dwLowDateTime;
    k.HighPart = ftKernel.dwHighDateTime;
    u.LowPart = ftUser.dwLowDateTime;
    u.HighPart = ftUser.dwHighDateTime;
    return static_cast<double>(k.QuadPart + u.QuadPart) * 1e-7;
}

void EnsureNvidiaAppLowLatencyProfile() {
    HMODULE hNvApi = LoadLibraryA("nvapi64.dll");
    if (!hNvApi) return;

    using PfnQI = void* (*)(unsigned int);
    auto qi = reinterpret_cast<PfnQI>(GetProcAddress(hNvApi, "nvapi_QueryInterface"));
    if (!qi) {
        FreeLibrary(hNvApi);
        return;
    }

    struct NvDRSSessionHandle__;
    struct NvDRSProfileHandle__;
    using NvDRSSessionHandle = NvDRSSessionHandle__*;
    using NvDRSProfileHandle = NvDRSProfileHandle__*;
    using NvU32 = uint32_t;
    using NvU8 = uint8_t;
    using NvAPI_UnicodeString = wchar_t[2048];
    auto makeVer = [](size_t sz, uint32_t ver) -> NvU32 {
        return static_cast<NvU32>(sz | (ver << 16));
    };

    struct NVDRS_PROFILE_V1 {
        NvU32 version;
        NvAPI_UnicodeString profileName;
        NvU32 gpuSupport;
        NvU32 isPredefined;
        NvU32 numOfApps;
        NvU32 numOfSettings;
    };
    struct NVDRS_APPLICATION_V1 {
        NvU32 version;
        NvU32 isPredefined;
        NvAPI_UnicodeString appName;
        NvAPI_UnicodeString userFriendlyName;
        NvAPI_UnicodeString launcher;
    };
    struct NVDRS_BINARY_SETTING {
        NvU32 valueLength;
        NvU8 valueData[4096];
    };
    struct NVDRS_SETTING_V1 {
        NvU32 version;
        NvAPI_UnicodeString settingName;
        NvU32 settingId;
        NvU32 settingType;
        NvU32 settingLocation;
        NvU32 isCurrentPredefined;
        NvU32 isPredefinedValid;
        union {
            NvU32 u32PredefinedValue;
            NVDRS_BINARY_SETTING binaryPredefinedValue;
            NvAPI_UnicodeString wszPredefinedValue;
        };
        union {
            NvU32 u32CurrentValue;
            NVDRS_BINARY_SETTING binaryCurrentValue;
            NvAPI_UnicodeString wszCurrentValue;
        };
    };

    auto nvInit = reinterpret_cast<int (*)()>(qi(0x0150E828));
    auto drsCreateSession = reinterpret_cast<int (*)(NvDRSSessionHandle*)>(qi(0x0694D52E));
    auto drsLoadSettings = reinterpret_cast<int (*)(NvDRSSessionHandle)>(qi(0x375DBD6B));
    auto drsFindProfByName = reinterpret_cast<int (*)(NvDRSSessionHandle, NvAPI_UnicodeString, NvDRSProfileHandle*)>(qi(0x7E4A9A0B));
    auto drsFindAppByName = reinterpret_cast<int (*)(NvDRSSessionHandle, NvAPI_UnicodeString, NvDRSProfileHandle*, NVDRS_APPLICATION_V1*)>(qi(0xEEE566B2));
    auto drsCreateProf = reinterpret_cast<int (*)(NvDRSSessionHandle, NVDRS_PROFILE_V1*, NvDRSProfileHandle*)>(qi(0xCC176068));
    auto drsCreateApp = reinterpret_cast<int (*)(NvDRSSessionHandle, NvDRSProfileHandle, NVDRS_APPLICATION_V1*)>(qi(0x4347A9DE));
    auto drsSetSetting = reinterpret_cast<int (*)(NvDRSSessionHandle, NvDRSProfileHandle, NVDRS_SETTING_V1*)>(qi(0x577DD202));
    auto drsSaveSettings = reinterpret_cast<int (*)(NvDRSSessionHandle)>(qi(0xFCBC7E14));
    auto drsDestroySession = reinterpret_cast<int (*)(NvDRSSessionHandle)>(qi(0xDAD9CFF8));

    if (!nvInit || !drsCreateSession || !drsLoadSettings || !drsFindProfByName ||
        !drsFindAppByName || !drsCreateProf || !drsCreateApp || !drsSetSetting ||
        !drsSaveSettings || !drsDestroySession) {
        FreeLibrary(hNvApi);
        return;
    }

    if (nvInit() != 0) {
        FreeLibrary(hNvApi);
        return;
    }

    NvDRSSessionHandle sess = nullptr;
    if (drsCreateSession(&sess) != 0 || !sess) {
        FreeLibrary(hNvApi);
        return;
    }

    if (drsLoadSettings(sess) == 0) {
        wchar_t exePath[MAX_PATH]{};
        const wchar_t* exeFile = L"opendesk-media.exe";
        if (GetModuleFileNameW(nullptr, exePath, MAX_PATH) > 0) {
            const wchar_t* slash = wcsrchr(exePath, L'\\');
            const wchar_t* fslash = wcsrchr(exePath, L'/');
            const wchar_t* base = (slash && fslash) ? (slash > fslash ? slash : fslash) : (slash ? slash : fslash);
            if (base && base[1]) exeFile = base + 1;
        }

        NvAPI_UnicodeString appKey{};
        wcsncpy_s(appKey, exeFile, _TRUNCATE);
        NvDRSProfileHandle hProf = nullptr;
        auto app = std::make_unique<NVDRS_APPLICATION_V1>();
        std::memset(app.get(), 0, sizeof(*app));
        app->version = makeVer(sizeof(NVDRS_APPLICATION_V1), 1);

        if (drsFindAppByName(sess, appKey, &hProf, app.get()) != 0 || !hProf) {
            NvAPI_UnicodeString profName{};
            wcscpy_s(profName, L"OpenDesk Media Sidecar");
            if (drsFindProfByName(sess, profName, &hProf) != 0 || !hProf) {
                auto prof = std::make_unique<NVDRS_PROFILE_V1>();
                std::memset(prof.get(), 0, sizeof(*prof));
                prof->version = makeVer(sizeof(NVDRS_PROFILE_V1), 1);
                wcscpy_s(prof->profileName, L"OpenDesk Media Sidecar");
                if (drsCreateProf(sess, prof.get(), &hProf) != 0) {
                    hProf = nullptr;
                }
            }
            if (hProf) {
                std::memset(app.get(), 0, sizeof(*app));
                app->version = makeVer(sizeof(NVDRS_APPLICATION_V1), 1);
                wcsncpy_s(app->appName, exeFile, _TRUNCATE);
                wcscpy_s(app->userFriendlyName, L"OpenDesk Media Sidecar");
                if (drsCreateApp(sess, hProf, app.get()) == 0) {
                    auto stg = std::make_unique<NVDRS_SETTING_V1>();
                    std::memset(stg.get(), 0, sizeof(*stg));
                    stg->version = makeVer(sizeof(NVDRS_SETTING_V1), 1);
                    stg->settingId = 0x1057EB71u;       // PREFERRED_PSTATE_ID
                    stg->settingType = 0;               // NVDRS_DWORD_TYPE
                    stg->u32CurrentValue = 0x00000001u; // PREFERRED_PSTATE_PREFER_MAX
                    if (drsSetSetting(sess, hProf, stg.get()) == 0) {
                        drsSaveSettings(sess);
                    }
                }
            }
        }
    }

    drsDestroySession(sess);
    FreeLibrary(hNvApi);
}

struct ComInitGuard {
    bool mf_started = false;
    bool wsa_started = false;
    bool timer_started = false;
    ComInitGuard() {
        SetPriorityClass(GetCurrentProcess(), HIGH_PRIORITY_CLASS);
        PROCESS_POWER_THROTTLING_STATE ppts{};
        ppts.Version = PROCESS_POWER_THROTTLING_CURRENT_VERSION;
        ppts.ControlMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED;
        ppts.StateMask = 0;
        SetProcessInformation(GetCurrentProcess(), ProcessPowerThrottling, &ppts, sizeof(ppts));
        CoInitializeEx(nullptr, COINIT_MULTITHREADED);
        if (SUCCEEDED(MFStartup(MF_VERSION))) mf_started = true;
        WSADATA wsa{};
        if (WSAStartup(MAKEWORD(2, 2), &wsa) == 0) wsa_started = true;
        if (timeBeginPeriod(1) == TIMERR_NOERROR) timer_started = true;
    }
    ~ComInitGuard() {
        if (timer_started) timeEndPeriod(1);
        if (wsa_started) WSACleanup();
        if (mf_started) MFShutdown();
        CoUninitialize();
    }
};

struct AdapterInfo {
    uint32_t index = 0;
    uint32_t vendor_id = 0;
    std::string name;
    double vram_mb = 0.0;
    bool has_output = false;
    int output_w = 0;
    int output_h = 0;
};

struct EncoderCandidate {
    std::string codec;      // "h264" | "hevc" | "av1"
    std::string name;       // MFT friendly name
    std::string vendor;     // "nvidia" | "intel" | "amd" | "microsoft" | "other"
    int priority = 99;
    bool hardware = false;
    GUID subtype{};
};

std::string InferVendor(const std::string& name) {
    std::string low = ToLowerAscii(name);
    if (low.find("nvidia") != std::string::npos || low.find("nvenc") != std::string::npos) return "nvidia";
    if (low.find("intel") != std::string::npos || low.find("quick sync") != std::string::npos) return "intel";
    if (low.find("amd") != std::string::npos || low.find("radeon") != std::string::npos || low.find("amf") != std::string::npos) return "amd";
    if (low.find("microsoft") != std::string::npos) return "microsoft";
    return "other";
}

int VendorPriority(const std::string& vendor) {
    if (vendor == "nvidia") return 1;
    if (vendor == "amd") return 2;
    if (vendor == "intel") return 3;
    if (vendor == "microsoft") return 50;
    return 20;
}

uint32_t VendorIdFromName(const std::string& vendor) {
    if (vendor == "nvidia") return 0x10DE;
    if (vendor == "intel") return 0x8086;
    if (vendor == "amd") return 0x1002;
    return 0;
}

std::vector<AdapterInfo> EnumerateAdapters() {
    std::vector<AdapterInfo> list;
    ComPtr<IDXGIFactory1> factory;
    if (FAILED(CreateDXGIFactory1(IID_PPV_ARGS(&factory)))) return list;
    for (UINT i = 0;; ++i) {
        ComPtr<IDXGIAdapter1> adp;
        if (factory->EnumAdapters1(i, &adp) == DXGI_ERROR_NOT_FOUND) break;
        DXGI_ADAPTER_DESC1 desc{};
        if (FAILED(adp->GetDesc1(&desc))) continue;
        if (desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) continue;
        AdapterInfo info;
        info.index = i;
        info.vendor_id = desc.VendorId;
        info.name = WideToUtf8(desc.Description);
        info.vram_mb = static_cast<double>(desc.DedicatedVideoMemory) / (1024.0 * 1024.0);
        ComPtr<IDXGIOutput> out;
        if (SUCCEEDED(adp->EnumOutputs(0, &out))) {
            DXGI_OUTPUT_DESC od{};
            if (SUCCEEDED(out->GetDesc(&od))) {
                info.has_output = true;
                info.output_w = od.DesktopCoordinates.right - od.DesktopCoordinates.left;
                info.output_h = od.DesktopCoordinates.bottom - od.DesktopCoordinates.top;
            }
        }
        list.push_back(std::move(info));
    }
    return list;
}

std::vector<EncoderCandidate> EnumerateEncoders() {
    std::vector<EncoderCandidate> out;
    struct CodecSpec {
        const char* name;
        GUID guid;
    };
    const CodecSpec codecs[] = {
        { "h264", MFVideoFormat_H264 },
        { "hevc", MFVideoFormat_HEVC },
        { "av1",  MakeVideoSubtypeGuid(FCC_AV01) },
    };

    for (const auto& c : codecs) {
        MFT_REGISTER_TYPE_INFO outInfo{ MFMediaType_Video, c.guid };
        IMFActivate** ppActivate = nullptr;
        UINT32 count = 0;
        UINT32 flags = MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_SYNCMFT | MFT_ENUM_FLAG_ASYNCMFT | MFT_ENUM_FLAG_SORTANDFILTER;
        HRESULT hr = MFTEnumEx(MFT_CATEGORY_VIDEO_ENCODER, flags, nullptr, &outInfo, &ppActivate, &count);
        if (FAILED(hr) || !ppActivate) continue;
        for (UINT32 i = 0; i < count; ++i) {
            WCHAR* fname = nullptr;
            UINT32 flen = 0;
            std::string mftName = "MFT";
            if (SUCCEEDED(ppActivate[i]->GetAllocatedString(MFT_FRIENDLY_NAME_Attribute, &fname, &flen)) && fname) {
                mftName = WideToUtf8(fname);
                CoTaskMemFree(fname);
            }
            std::string vendor = InferVendor(mftName);
            bool isHw = (vendor == "nvidia" || vendor == "intel" || vendor == "amd");
            if (!isHw) {
                // Only include non-HW if explicitly software fallback (Microsoft)
                if (vendor != "microsoft") {
                    ppActivate[i]->Release();
                    continue;
                }
            }
            EncoderCandidate cand;
            cand.codec = c.name;
            cand.name = mftName;
            cand.vendor = vendor;
            cand.hardware = isHw;
            cand.priority = isHw ? VendorPriority(vendor) : 90;
            cand.subtype = c.guid;
            out.push_back(std::move(cand));
            ppActivate[i]->Release();
        }
        CoTaskMemFree(ppActivate);
    }
    std::sort(out.begin(), out.end(), [](const EncoderCandidate& a, const EncoderCandidate& b) {
        if (a.hardware != b.hardware) return a.hardware > b.hardware;
        if (a.priority != b.priority) return a.priority < b.priority;
        return a.name < b.name;
    });
    return out;
}

std::string BuildProbeJson(const std::vector<AdapterInfo>& adapters, const std::vector<EncoderCandidate>& encoders) {
    std::ostringstream ss;
    ss << "{\"available\":true,\"adapters\":[";
    for (size_t i = 0; i < adapters.size(); ++i) {
        if (i) ss << ",";
        ss << "{\"index\":" << adapters[i].index
           << ",\"vendor_id\":" << adapters[i].vendor_id
           << ",\"name\":\"" << JsonEscape(adapters[i].name) << "\""
           << ",\"vram_mb\":" << static_cast<int>(adapters[i].vram_mb)
           << ",\"has_output\":" << (adapters[i].has_output ? "true" : "false")
           << ",\"output_w\":" << adapters[i].output_w
           << ",\"output_h\":" << adapters[i].output_h << "}";
    }
    ss << "],\"encoders\":[";
    for (size_t i = 0; i < encoders.size(); ++i) {
        if (i) ss << ",";
        ss << "{\"codec\":\"" << encoders[i].codec << "\""
           << ",\"name\":\"" << JsonEscape(encoders[i].name) << "\""
           << ",\"vendor\":\"" << encoders[i].vendor << "\""
           << ",\"hardware\":" << (encoders[i].hardware ? "true" : "false") << "}";
    }
    ss << "]}";
    return ss.str();
}

struct StreamConfig {
    int width = 1920;          // 0 = native capture width
    int height = 1080;         // 0 = native capture height
    int fps = 60;
    int bitrate_mbps = 25;
    std::string codec = "h264";       // "auto" | "h264" | "hevc" | "av1"
    std::string mode = "gaming";      // "gaming" | "work"
    std::string source = "dxgi";      // "dxgi" | "gpu_surface"
    int monitor_idx = 0;
};

// Frame header sent over loopback TCP before each Annex-B Access Unit (32 bytes LE)
#pragma pack(push, 1)
struct FramePacketHeader {
    char magic[4];       // "ODAU"
    uint8_t codec;       // 1=H264, 2=HEVC, 3=AV1
    uint8_t flags;       // bit0=keyframe, bit1=adaptive_idle
    uint16_t width;
    uint16_t height;
    uint16_t reserved;
    uint64_t pts_us;
    uint32_t capture_us;
    uint32_t encode_us;
    uint32_t payload_len;
};
#pragma pack(pop)
static_assert(sizeof(FramePacketHeader) == 32, "FramePacketHeader must be 32 bytes");

struct EncodedAccessUnit {
    uint8_t codec_id = 1;
    bool is_keyframe = false;
    bool adaptive_idle = false;
    uint16_t width = 0;
    uint16_t height = 0;
    uint64_t pts_us = 0;
    uint32_t capture_us = 0;
    uint32_t encode_us = 0;
    std::vector<uint8_t> data;
};

// Inspect Annex-B payload for SPS/PPS/IDR
bool ContainsH264Sps(const uint8_t* p, size_t n) {
    if (n < 5) return false;
    for (size_t i = 0; i + 4 < n; ++i) {
        if (p[i] == 0 && p[i + 1] == 0) {
            size_t sc = 0;
            if (p[i + 2] == 1) sc = 3;
            else if (i + 5 < n && p[i + 2] == 0 && p[i + 3] == 1) sc = 4;
            if (sc > 0) {
                uint8_t nalType = p[i + sc] & 0x1F;
                if (nalType == 7) return true;
            }
        }
    }
    return false;
}

bool ContainsH264Idr(const uint8_t* p, size_t n) {
    if (n < 5) return false;
    for (size_t i = 0; i + 4 < n; ++i) {
        if (p[i] == 0 && p[i + 1] == 0) {
            size_t sc = 0;
            if (p[i + 2] == 1) sc = 3;
            else if (i + 5 < n && p[i + 2] == 0 && p[i + 3] == 1) sc = 4;
            if (sc > 0) {
                uint8_t nalType = p[i + sc] & 0x1F;
                if (nalType == 5) return true;
            }
        }
    }
    return false;
}

class NvencD3D11Encoder {
public:
    NvencD3D11Encoder() = default;
    ~NvencD3D11Encoder() { Shutdown(); }

    bool Init(
        ID3D11Device* d3dDevice,
        const std::string& codec,
        int width,
        int height,
        int fps,
        int bitrateMbps,
        ID3D11Texture2D* const* inputRing,
        int ringCount,
        std::string& errOut,
        NV_ENC_BUFFER_FORMAT inputFmt = NV_ENC_BUFFER_FORMAT_NV12
    ) {
        Shutdown();
        m_dll = LoadLibraryA("nvEncodeAPI64.dll");
        if (!m_dll) {
            errOut = "nvEncodeAPI64.dll not found";
            return false;
        }
        using PfnCreateInstance = NVENCSTATUS(NVENCAPI*)(NV_ENCODE_API_FUNCTION_LIST*);
        auto createFn = reinterpret_cast<PfnCreateInstance>(GetProcAddress(m_dll, "NvEncodeAPICreateInstance"));
        if (!createFn) {
            errOut = "NvEncodeAPICreateInstance symbol missing";
            Shutdown();
            return false;
        }

        m_fn.version = NV_ENCODE_API_FUNCTION_LIST_VER;
        if (createFn(&m_fn) != NV_ENC_SUCCESS) {
            errOut = "NvEncodeAPICreateInstance failed";
            Shutdown();
            return false;
        }

        NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS openParams{};
        openParams.version = NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER;
        openParams.deviceType = NV_ENC_DEVICE_TYPE_DIRECTX;
        openParams.device = d3dDevice;
        openParams.apiVersion = NVENCAPI_VERSION;

        NVENCSTATUS st = m_fn.nvEncOpenEncodeSessionEx(&openParams, &m_encoder);
        if (st != NV_ENC_SUCCESS || !m_encoder) {
            errOut = "nvEncOpenEncodeSessionEx failed (" + std::to_string(st) + ")";
            Shutdown();
            return false;
        }

        GUID codecGuid = NV_ENC_CODEC_H264_GUID;
        if (codec == "hevc") codecGuid = NV_ENC_CODEC_HEVC_GUID;
        else if (codec == "av1") codecGuid = NV_ENC_CODEC_AV1_GUID;

        uint32_t guidCount = 0;
        if (m_fn.nvEncGetEncodeGUIDCount(m_encoder, &guidCount) != NV_ENC_SUCCESS || guidCount == 0) {
            errOut = "nvEncGetEncodeGUIDCount failed";
            Shutdown();
            return false;
        }
        std::vector<GUID> guids(guidCount);
        if (m_fn.nvEncGetEncodeGUIDs(m_encoder, guids.data(), guidCount, &guidCount) != NV_ENC_SUCCESS) {
            errOut = "nvEncGetEncodeGUIDs failed";
            Shutdown();
            return false;
        }
        bool supported = false;
        for (uint32_t i = 0; i < guidCount; ++i) {
            if (IsEqualGUID(guids[i], codecGuid)) {
                supported = true;
                break;
            }
        }
        if (!supported) {
            errOut = "Requested codec not supported by this NVIDIA GPU";
            Shutdown();
            return false;
        }

        NV_ENC_PRESET_CONFIG presetCfg{};
        presetCfg.version = NV_ENC_PRESET_CONFIG_VER;
        presetCfg.presetCfg.version = NV_ENC_CONFIG_VER;
        st = m_fn.nvEncGetEncodePresetConfigEx(
            m_encoder,
            codecGuid,
            NV_ENC_PRESET_P1_GUID,
            NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY,
            &presetCfg
        );
        if (st != NV_ENC_SUCCESS) {
            errOut = "nvEncGetEncodePresetConfigEx failed (" + std::to_string(st) + ")";
            Shutdown();
            return false;
        }

        NV_ENC_CONFIG encCfg = presetCfg.presetCfg;
        encCfg.version = NV_ENC_CONFIG_VER;
        uint32_t gop = static_cast<uint32_t>(std::max(30, fps * 2));
        uint32_t bps = static_cast<uint32_t>(std::min<int64_t>(120000000, int64_t(bitrateMbps) * 1000000LL));
        uint32_t vbv = std::max<uint32_t>(bps / static_cast<uint32_t>(std::max(1, fps)), 65536u);

        encCfg.gopLength = gop;
        encCfg.frameIntervalP = 1; // Strictly IPPP (zero B-frames, zero reorder delay)
        const uint64_t avgPct = (fps <= 100) ? 82ULL : 65ULL;
        uint32_t avgBps = std::max<uint32_t>(1800000u, static_cast<uint32_t>((uint64_t(bps) * avgPct) / 100ULL));
        uint32_t vbvVbr = std::max<uint32_t>(bps / static_cast<uint32_t>(std::max(10, fps / 2)), 131072u);
        encCfg.rcParams.rateControlMode = NV_ENC_PARAMS_RC_VBR;
        encCfg.rcParams.averageBitRate = avgBps;
        encCfg.rcParams.maxBitRate = bps;
        encCfg.rcParams.vbvBufferSize = vbvVbr;
        encCfg.rcParams.vbvInitialDelay = vbvVbr;
        encCfg.rcParams.zeroReorderDelay = 1;
        encCfg.rcParams.multiPass = NV_ENC_MULTI_PASS_DISABLED;
        // Spatial AQ shifts quantization bits onto crisp text/UI edges (zero reorder latency)
        encCfg.rcParams.enableAQ = (fps <= 100 && width <= 2560) ? 1u : 0u;
        encCfg.rcParams.aqStrength = (encCfg.rcParams.enableAQ != 0u) ? 6u : 0u;
        encCfg.rcParams.enableLookahead = 0;

        const bool isHdColor = (height >= 720);
        if (codec == "h264") {
            encCfg.encodeCodecConfig.h264Config.repeatSPSPPS = 1;
            encCfg.encodeCodecConfig.h264Config.disableSPSPPS = 0;
            encCfg.encodeCodecConfig.h264Config.outputAUD = 0;
            encCfg.encodeCodecConfig.h264Config.enableFillerDataInsertion = 0;
            encCfg.encodeCodecConfig.h264Config.idrPeriod = gop;
            encCfg.encodeCodecConfig.h264Config.level = NV_ENC_LEVEL_AUTOSELECT;
            encCfg.encodeCodecConfig.h264Config.chromaFormatIDC = 1;
            auto& vui = encCfg.encodeCodecConfig.h264Config.h264VUIParameters;
            vui.videoSignalTypePresentFlag = 1;
            vui.videoFormat = NV_ENC_VUI_VIDEO_FORMAT_UNSPECIFIED;
            vui.videoFullRangeFlag = 0; // Matches D3D11VideoProcessor 16..235 YCbCr output
            vui.colourDescriptionPresentFlag = 1;
            vui.colourPrimaries = isHdColor ? NV_ENC_VUI_COLOR_PRIMARIES_BT709 : NV_ENC_VUI_COLOR_PRIMARIES_SMPTE170M;
            vui.transferCharacteristics = isHdColor ? NV_ENC_VUI_TRANSFER_CHARACTERISTIC_BT709 : NV_ENC_VUI_TRANSFER_CHARACTERISTIC_SMPTE170M;
            vui.colourMatrix = isHdColor ? NV_ENC_VUI_MATRIX_COEFFS_BT709 : NV_ENC_VUI_MATRIX_COEFFS_SMPTE170M;
            vui.bitstreamRestrictionFlag = 1;
            vui.timingInfoPresentFlag = 1;
            vui.numUnitInTicks = 1;
            vui.timeScale = static_cast<uint32_t>(std::max(1, fps) * 2);
        } else if (codec == "hevc") {
            encCfg.encodeCodecConfig.hevcConfig.repeatSPSPPS = 1;
            encCfg.encodeCodecConfig.hevcConfig.disableSPSPPS = 0;
            encCfg.encodeCodecConfig.hevcConfig.outputAUD = 0;
            encCfg.encodeCodecConfig.hevcConfig.enableFillerDataInsertion = 0;
            encCfg.encodeCodecConfig.hevcConfig.idrPeriod = gop;
            encCfg.encodeCodecConfig.hevcConfig.level = NV_ENC_LEVEL_AUTOSELECT;
            encCfg.encodeCodecConfig.hevcConfig.chromaFormatIDC = 1;
            auto& vui = encCfg.encodeCodecConfig.hevcConfig.hevcVUIParameters;
            vui.videoSignalTypePresentFlag = 1;
            vui.videoFormat = NV_ENC_VUI_VIDEO_FORMAT_UNSPECIFIED;
            vui.videoFullRangeFlag = 0;
            vui.colourDescriptionPresentFlag = 1;
            vui.colourPrimaries = isHdColor ? NV_ENC_VUI_COLOR_PRIMARIES_BT709 : NV_ENC_VUI_COLOR_PRIMARIES_SMPTE170M;
            vui.transferCharacteristics = isHdColor ? NV_ENC_VUI_TRANSFER_CHARACTERISTIC_BT709 : NV_ENC_VUI_TRANSFER_CHARACTERISTIC_SMPTE170M;
            vui.colourMatrix = isHdColor ? NV_ENC_VUI_MATRIX_COEFFS_BT709 : NV_ENC_VUI_MATRIX_COEFFS_SMPTE170M;
        } else if (codec == "av1") {
            encCfg.encodeCodecConfig.av1Config.repeatSeqHdr = 1;
            encCfg.encodeCodecConfig.av1Config.enableBitstreamPadding = 0;
            encCfg.encodeCodecConfig.av1Config.idrPeriod = gop;
            encCfg.encodeCodecConfig.av1Config.level = NV_ENC_LEVEL_AUTOSELECT;
            encCfg.encodeCodecConfig.av1Config.chromaFormatIDC = 1;
        }

        NV_ENC_INITIALIZE_PARAMS initParams{};
        initParams.version = NV_ENC_INITIALIZE_PARAMS_VER;
        initParams.encodeGUID = codecGuid;
        initParams.presetGUID = NV_ENC_PRESET_P1_GUID;
        initParams.encodeWidth = static_cast<uint32_t>(width);
        initParams.encodeHeight = static_cast<uint32_t>(height);
        initParams.darWidth = static_cast<uint32_t>(width);
        initParams.darHeight = static_cast<uint32_t>(height);
        initParams.frameRateNum = static_cast<uint32_t>(std::max(1, fps));
        initParams.frameRateDen = 1;
        initParams.enableEncodeAsync = 0;
        initParams.enablePTD = 1;
        initParams.encodeConfig = &encCfg;
        initParams.tuningInfo = NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY;

        if (codec == "h264") {
            // Prefer High Profile (CABAC + 8x8 DCT) for razor-sharp UI/text edges at identical bitrate
            GUID origProf = encCfg.profileGUID;
            GUID h264Profiles[] = {
                NV_ENC_H264_PROFILE_HIGH_GUID,
                NV_ENC_H264_PROFILE_MAIN_GUID,
                NV_ENC_H264_PROFILE_BASELINE_GUID,
                origProf
            };
            st = NV_ENC_ERR_GENERIC;
            for (const GUID& prof : h264Profiles) {
                encCfg.profileGUID = prof;
                if (IsEqualGUID(prof, NV_ENC_H264_PROFILE_HIGH_GUID)) {
                    encCfg.encodeCodecConfig.h264Config.entropyCodingMode = NV_ENC_H264_ENTROPY_CODING_MODE_CABAC;
                    encCfg.encodeCodecConfig.h264Config.adaptiveTransformMode = NV_ENC_H264_ADAPTIVE_TRANSFORM_ENABLE;
                } else if (IsEqualGUID(prof, NV_ENC_H264_PROFILE_MAIN_GUID)) {
                    encCfg.encodeCodecConfig.h264Config.entropyCodingMode = NV_ENC_H264_ENTROPY_CODING_MODE_CABAC;
                    encCfg.encodeCodecConfig.h264Config.adaptiveTransformMode = NV_ENC_H264_ADAPTIVE_TRANSFORM_AUTOSELECT;
                } else {
                    encCfg.encodeCodecConfig.h264Config.entropyCodingMode = NV_ENC_H264_ENTROPY_CODING_MODE_CAVLC;
                    encCfg.encodeCodecConfig.h264Config.adaptiveTransformMode = NV_ENC_H264_ADAPTIVE_TRANSFORM_DISABLE;
                }
                st = m_fn.nvEncInitializeEncoder(m_encoder, &initParams);
                if (st == NV_ENC_SUCCESS) break;
            }
        } else {
            st = m_fn.nvEncInitializeEncoder(m_encoder, &initParams);
        }
        if (st != NV_ENC_SUCCESS) {
            errOut = "nvEncInitializeEncoder failed (" + std::to_string(st) + ")";
            Shutdown();
            return false;
        }

        NV_ENC_CREATE_BITSTREAM_BUFFER bsParams{};
        bsParams.version = NV_ENC_CREATE_BITSTREAM_BUFFER_VER;
        st = m_fn.nvEncCreateBitstreamBuffer(m_encoder, &bsParams);
        if (st != NV_ENC_SUCCESS || !bsParams.bitstreamBuffer) {
            errOut = "nvEncCreateBitstreamBuffer failed (" + std::to_string(st) + ")";
            Shutdown();
            return false;
        }
        m_bitstream = bsParams.bitstreamBuffer;

        m_regResources.resize(static_cast<size_t>(ringCount), nullptr);
        for (int i = 0; i < ringCount; ++i) {
            NV_ENC_REGISTER_RESOURCE reg{};
            reg.version = NV_ENC_REGISTER_RESOURCE_VER;
            reg.resourceType = NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX;
            reg.width = static_cast<uint32_t>(width);
            reg.height = static_cast<uint32_t>(height);
            reg.pitch = 0; // Driver reads D3D11 pitch directly
            reg.subResourceIndex = 0;
            reg.resourceToRegister = static_cast<void*>(inputRing[i]);
            reg.bufferFormat = inputFmt;
            reg.bufferUsage = NV_ENC_INPUT_IMAGE;
            st = m_fn.nvEncRegisterResource(m_encoder, &reg);
            if (st != NV_ENC_SUCCESS || !reg.registeredResource) {
                errOut = "nvEncRegisterResource failed (" + std::to_string(st) + ")";
                Shutdown();
                return false;
            }
            m_regResources[static_cast<size_t>(i)] = reg.registeredResource;
        }

        m_initParams = initParams;
        m_encCfg = encCfg;
        m_initParams.encodeConfig = &m_encCfg;
        m_fps = std::max(1, fps);
        m_width = width;
        m_height = height;
        m_codec = codec;
        m_frameIdx = 0;
        m_initialized = true;
        return true;
    }

    bool ReconfigureEncoder() {
        if (!m_initialized || !m_encoder || !m_fn.nvEncReconfigureEncoder) return false;
        NV_ENC_RECONFIGURE_PARAMS reconf{};
        reconf.version = NV_ENC_RECONFIGURE_PARAMS_VER;
        reconf.reInitEncodeParams = m_initParams;
        reconf.reInitEncodeParams.encodeConfig = &m_encCfg;
        reconf.resetEncoder = 0;
        reconf.forceIDR = 0;
        NVENCSTATUS st = m_fn.nvEncReconfigureEncoder(m_encoder, &reconf);
        if (st == NV_ENC_ERR_UNSUPPORTED_PARAM) {
            reconf.resetEncoder = 1;
            reconf.forceIDR = 1;
            st = m_fn.nvEncReconfigureEncoder(m_encoder, &reconf);
        }
        return st == NV_ENC_SUCCESS;
    }

    bool UpdateBitrate(int bitrateMbps) {
        if (!m_initialized || !m_encoder || !m_fn.nvEncReconfigureEncoder) return false;
        int clamped = std::max(2, std::min(120, bitrateMbps));
        uint32_t bps = static_cast<uint32_t>(std::min<int64_t>(120000000, int64_t(clamped) * 1000000LL));
        const uint64_t avgPct = (m_fps <= 100) ? 82ULL : 65ULL;
        uint32_t avgBps = std::max<uint32_t>(1800000u, static_cast<uint32_t>((uint64_t(bps) * avgPct) / 100ULL));
        uint32_t vbv = std::max<uint32_t>(bps / static_cast<uint32_t>(std::max(10, m_fps / 2)), 131072u);
        m_encCfg.rcParams.rateControlMode = NV_ENC_PARAMS_RC_VBR;
        m_encCfg.rcParams.averageBitRate = avgBps;
        m_encCfg.rcParams.maxBitRate = bps;
        m_encCfg.rcParams.vbvBufferSize = vbv;
        m_encCfg.rcParams.vbvInitialDelay = vbv;
        return ReconfigureEncoder();
    }

    bool UpdateFrameRateAndBitrate(int fps, int bitrateMbps) {
        if (!m_initialized || !m_encoder || !m_fn.nvEncReconfigureEncoder) return false;
        int clampedFps = std::max(1, std::min(240, fps));
        int clampedBr = std::max(2, std::min(120, bitrateMbps));
        uint32_t gop = static_cast<uint32_t>(std::max(30, clampedFps * 2));
        uint32_t bps = static_cast<uint32_t>(std::min<int64_t>(120000000, int64_t(clampedBr) * 1000000LL));
        const uint64_t avgPct = (clampedFps <= 100) ? 82ULL : 65ULL;
        uint32_t avgBps = std::max<uint32_t>(1800000u, static_cast<uint32_t>((uint64_t(bps) * avgPct) / 100ULL));
        uint32_t vbv = std::max<uint32_t>(bps / static_cast<uint32_t>(std::max(10, clampedFps / 2)), 131072u);

        m_fps = clampedFps;
        m_initParams.frameRateNum = static_cast<uint32_t>(clampedFps);
        m_initParams.frameRateDen = 1;
        m_encCfg.gopLength = gop;
        if (m_codec == "h264") {
            m_encCfg.encodeCodecConfig.h264Config.idrPeriod = gop;
            m_encCfg.encodeCodecConfig.h264Config.h264VUIParameters.timeScale =
                static_cast<uint32_t>(clampedFps * 2);
        } else if (m_codec == "hevc") {
            m_encCfg.encodeCodecConfig.hevcConfig.idrPeriod = gop;
        } else if (m_codec == "av1") {
            m_encCfg.encodeCodecConfig.av1Config.idrPeriod = gop;
        }
        m_encCfg.rcParams.rateControlMode = NV_ENC_PARAMS_RC_VBR;
        m_encCfg.rcParams.averageBitRate = avgBps;
        m_encCfg.rcParams.maxBitRate = bps;
        m_encCfg.rcParams.vbvBufferSize = vbv;
        m_encCfg.rcParams.vbvInitialDelay = vbv;
        return ReconfigureEncoder();
    }

    bool EncodeSlot(int slot, uint64_t ptsUs, bool forceKey, EncodedAccessUnit& outUnit) {
        if (!m_initialized || slot < 0 || static_cast<size_t>(slot) >= m_regResources.size()) return false;
        NV_ENC_MAP_INPUT_RESOURCE map{};
        map.version = NV_ENC_MAP_INPUT_RESOURCE_VER;
        map.registeredResource = m_regResources[static_cast<size_t>(slot)];
        if (m_fn.nvEncMapInputResource(m_encoder, &map) != NV_ENC_SUCCESS || !map.mappedResource) {
            return false;
        }

        NV_ENC_PIC_PARAMS pic{};
        pic.version = NV_ENC_PIC_PARAMS_VER;
        pic.inputWidth = static_cast<uint32_t>(m_width);
        pic.inputHeight = static_cast<uint32_t>(m_height);
        pic.inputPitch = static_cast<uint32_t>(m_width);
        pic.inputBuffer = map.mappedResource;
        pic.bufferFmt = map.mappedBufferFmt;
        pic.outputBitstream = m_bitstream;
        pic.pictureStruct = NV_ENC_PIC_STRUCT_FRAME;
        pic.inputTimeStamp = ptsUs;
        pic.frameIdx = m_frameIdx++;
        if (forceKey) {
            pic.encodePicFlags = NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS;
        }

        NVENCSTATUS encSt = m_fn.nvEncEncodePicture(m_encoder, &pic);
        if (encSt != NV_ENC_SUCCESS) {
            m_fn.nvEncUnmapInputResource(m_encoder, map.mappedResource);
            return false;
        }

        NV_ENC_LOCK_BITSTREAM lock{};
        lock.version = NV_ENC_LOCK_BITSTREAM_VER;
        lock.outputBitstream = m_bitstream;
        if (m_fn.nvEncLockBitstream(m_encoder, &lock) != NV_ENC_SUCCESS) {
            m_fn.nvEncUnmapInputResource(m_encoder, map.mappedResource);
            return false;
        }

        const uint8_t* ptr = static_cast<const uint8_t*>(lock.bitstreamBufferPtr);
        if (ptr && lock.bitstreamSizeInBytes > 0) {
            outUnit.data.assign(ptr, ptr + lock.bitstreamSizeInBytes);
        } else {
            outUnit.data.clear();
        }
        outUnit.is_keyframe = (lock.pictureType == NV_ENC_PIC_TYPE_IDR || lock.pictureType == NV_ENC_PIC_TYPE_I);

        m_fn.nvEncUnlockBitstream(m_encoder, m_bitstream);
        m_fn.nvEncUnmapInputResource(m_encoder, map.mappedResource);
        return !outUnit.data.empty();
    }

    void Shutdown() {
        if (m_encoder) {
            if (m_initialized) {
                NV_ENC_PIC_PARAMS eos{};
                eos.version = NV_ENC_PIC_PARAMS_VER;
                eos.encodePicFlags = NV_ENC_PIC_FLAG_EOS;
                m_fn.nvEncEncodePicture(m_encoder, &eos);
            }
            for (auto reg : m_regResources) {
                if (reg) m_fn.nvEncUnregisterResource(m_encoder, reg);
            }
            m_regResources.clear();
            if (m_bitstream) {
                m_fn.nvEncDestroyBitstreamBuffer(m_encoder, m_bitstream);
                m_bitstream = nullptr;
            }
            m_fn.nvEncDestroyEncoder(m_encoder);
            m_encoder = nullptr;
        }
        m_initialized = false;
        if (m_dll) {
            FreeLibrary(m_dll);
            m_dll = nullptr;
        }
    }

private:
    HMODULE m_dll = nullptr;
    NV_ENCODE_API_FUNCTION_LIST m_fn{};
    void* m_encoder = nullptr;
    void* m_bitstream = nullptr;
    std::vector<NV_ENC_REGISTERED_PTR> m_regResources;
    int m_width = 0;
    int m_height = 0;
    int m_fps = 60;
    std::string m_codec;
    uint32_t m_frameIdx = 0;
    bool m_initialized = false;
    NV_ENC_INITIALIZE_PARAMS m_initParams{};
    NV_ENC_CONFIG m_encCfg{};
};

struct HighResWaitTimer {
    HANDLE handle = nullptr;
    HighResWaitTimer() {
        handle = CreateWaitableTimerExW(nullptr, nullptr, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS);
    }
    ~HighResWaitTimer() {
        if (handle) CloseHandle(handle);
    }
};

inline void PaceSleepOrYield(double remMs, int targetFps) {
    if (remMs <= 1.0) {
        YieldProcessor();
        return;
    }
    thread_local HighResWaitTimer tmr;
    if (tmr.handle) {
        double waitMs = std::min(remMs - 0.65, 20.0);
        if (waitMs > 0.1) {
            LARGE_INTEGER due{};
            due.QuadPart = -static_cast<LONGLONG>(waitMs * 10000.0);
            if (SetWaitableTimerEx(tmr.handle, &due, 0, nullptr, nullptr, nullptr, 0)) {
                WaitForSingleObject(tmr.handle, INFINITE);
            }
        }
        YieldProcessor();
        return;
    }
    if (targetFps >= 120) {
        if (remMs > 1.8) Sleep(1);
        else YieldProcessor();
    } else {
        if (remMs > 1.5) Sleep(static_cast<DWORD>(std::min(remMs - 1.0, 20.0)));
        else YieldProcessor();
    }
}

class GpuMediaPipeline {
public:
    GpuMediaPipeline() = default;
    ~GpuMediaPipeline() { Shutdown(); }

    bool Init(const StreamConfig& cfg, std::string& errOut) {
        Shutdown();
        m_cfg = cfg;
        if (m_cfg.fps < 1) m_cfg.fps = 60;
        if (m_cfg.fps > 240) m_cfg.fps = 240;
        if (m_cfg.bitrate_mbps < 2) m_cfg.bitrate_mbps = 25;

        m_reqCodec = ToLowerAscii(m_cfg.codec);
        if (m_reqCodec == "auto" || m_reqCodec.empty()) m_reqCodec = "h264";

        static std::once_flag nvDrsOnce;
        std::call_once(nvDrsOnce, []() { EnsureNvidiaAppLowLatencyProfile(); });

        // 1. Select capture + encoder GPU strategy
        auto adapters = EnumerateAdapters();
        if (adapters.empty()) {
            errOut = "No hardware DXGI adapter found";
            return false;
        }

        ComPtr<IDXGIFactory1> factory;
        HRESULT hr = CreateDXGIFactory1(IID_PPV_ARGS(&factory));
        if (FAILED(hr)) {
            errOut = "CreateDXGIFactory1 failed";
            return false;
        }

        UINT chosenAdapterIdx = 0;
        UINT chosenOutputIdx = 0;
        std::string preferredVendor;

        if (m_cfg.source == "gpu_surface") {
            // Fast path: pick discrete NVIDIA adapter directly without 3.5s upfront MFT enumeration
            for (const auto& adp : adapters) {
                if (adp.vendor_id == 0x10DE) {
                    chosenAdapterIdx = adp.index;
                    preferredVendor = "nvidia";
                    break;
                }
            }
            if (preferredVendor.empty()) {
                auto encoders = EnumerateEncoders();
                // Pick highest-priority GPU vendor with matching hardware MFT (AMD -> Intel)
                for (const auto& ec : encoders) {
                    if (ec.codec != m_reqCodec || !ec.hardware) continue;
                    uint32_t vid = VendorIdFromName(ec.vendor);
                    for (const auto& adp : adapters) {
                        if (adp.vendor_id == vid) {
                            chosenAdapterIdx = adp.index;
                            preferredVendor = ec.vendor;
                            break;
                        }
                    }
                    if (!preferredVendor.empty()) break;
                }
            }
        } else if (m_cfg.source == "cross_gpu_surface") {
            // Deterministic Optimus Cross-Adapter benchmark: Adapter 0 / iGPU surface -> Discrete NVIDIA NVENC
            chosenAdapterIdx = adapters.front().index;
            for (const auto& adp : adapters) {
                if (adp.has_output || adp.vendor_id == 0x8086) {
                    chosenAdapterIdx = adp.index;
                    if (adp.vendor_id == 0x8086) preferredVendor = "intel";
                    else if (adp.vendor_id == 0x1002) preferredVendor = "amd";
                    else if (adp.vendor_id == 0x10DE) preferredVendor = "nvidia";
                    break;
                }
            }
        } else if (m_cfg.source == "gdi") {
            // Direct GDI -> discrete NVIDIA adapter (bypasses DXGI DuplicateOutput cleanly)
            chosenAdapterIdx = adapters.front().index;
            for (const auto& adp : adapters) {
                if (adp.vendor_id == 0x10DE) {
                    chosenAdapterIdx = adp.index;
                    preferredVendor = "nvidia";
                    break;
                }
            }
        } else {
            // Live desktop capture: bind to the DXGI adapter owning monitor_idx so DuplicateOutput runs same-GPU zero-copy
            int globalOut = 0;
            bool foundOut = false;
            for (const auto& adp : adapters) {
                ComPtr<IDXGIAdapter1> pAdp;
                if (FAILED(factory->EnumAdapters1(adp.index, &pAdp))) continue;
                for (UINT oi = 0;; ++oi) {
                    ComPtr<IDXGIOutput> pOut;
                    if (pAdp->EnumOutputs(oi, &pOut) == DXGI_ERROR_NOT_FOUND) break;
                    if (globalOut == m_cfg.monitor_idx) {
                        chosenAdapterIdx = adp.index;
                        chosenOutputIdx = oi;
                        if (adp.vendor_id == 0x10DE) preferredVendor = "nvidia";
                        else if (adp.vendor_id == 0x8086) preferredVendor = "intel";
                        else if (adp.vendor_id == 0x1002) preferredVendor = "amd";
                        foundOut = true;
                        break;
                    }
                    ++globalOut;
                }
                if (foundOut) break;
            }
        }

        // 2. Create D3D11 Device on chosenAdapterIdx with BGRA & Video support
        ComPtr<IDXGIAdapter1> pAdapter;
        if (FAILED(factory->EnumAdapters1(chosenAdapterIdx, &pAdapter))) {
            errOut = "Failed to get selected DXGI adapter";
            return false;
        }
        DXGI_ADAPTER_DESC1 adpDesc{};
        pAdapter->GetDesc1(&adpDesc);
        m_adapterName = WideToUtf8(adpDesc.Description);

        const D3D_FEATURE_LEVEL levels[] = { D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0 };
        UINT devFlags = D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT;
        hr = D3D11CreateDevice(
            pAdapter.Get(),
            D3D_DRIVER_TYPE_UNKNOWN,
            nullptr,
            devFlags,
            levels,
            2,
            D3D11_SDK_VERSION,
            &m_device,
            nullptr,
            &m_ctx
        );
        if (FAILED(hr)) {
            errOut = "D3D11CreateDevice failed";
            return false;
        }
        m_device.As(&m_videoDevice);
        m_ctx.As(&m_videoCtx);
        m_ctx.As(&m_ctx1);

        // Enable multithread protection for Media Foundation DXGI device sharing
        ComPtr<ID3D10Multithread> mt;
        if (SUCCEEDED(m_device.As(&mt)) && mt) {
            mt->SetMultithreadProtected(TRUE);
        }

        // 3. Initialize source dimensions + DXGI Duplication / GDI / GPU surface
        int capW = 1920, capH = 1080;
        if (m_cfg.source == "gpu_surface" || m_cfg.source == "cross_gpu_surface") {
            capW = (m_cfg.width > 0) ? (m_cfg.width & ~1) : 1920;
            capH = (m_cfg.height > 0) ? (m_cfg.height & ~1) : 1080;
            if (!InitSyntheticSurface(capW, capH)) {
                errOut = "Failed to initialize GPU VRAM synthetic surface";
                return false;
            }
            m_captureBackend = (m_cfg.source == "cross_gpu_surface") ? "CROSS_GPU_SURFACE" : "GPU_SURFACE";
        } else if (m_cfg.source == "gdi") {
            if (!InitGdiCapture()) {
                errOut = "Failed to initialize GDI capture";
                return false;
            }
            capW = m_gdiW;
            capH = m_gdiH;
            m_captureBackend = "GDI_D3D11";
        } else {
            m_adapter = pAdapter;
            m_outputIdx = chosenOutputIdx;
            m_wantDxgiRecovery = false;
            m_lastDxgiRetry = std::chrono::steady_clock::now();
            if (!InitLiveCapture(pAdapter.Get(), chosenOutputIdx, capW, capH)) {
                errOut = "Failed to initialize both DXGI Duplication and GDI capture";
                return false;
            }
        }

        // If live desktop DXGI DuplicateOutput failed (e.g. headless/UAC session) and forced GDI_D3D11
        // on an iGPU while a discrete NVIDIA NVENC adapter exists, switch to discrete GPU for GDI->NVENC!
        if (m_cfg.source != "gpu_surface" && m_captureBackend == "GDI_D3D11" && adpDesc.VendorId != 0x10DE) {
            for (const auto& adp : adapters) {
                if (adp.vendor_id == 0x10DE) {
                    ComPtr<IDXGIAdapter1> nvAdp;
                    ComPtr<ID3D11Device> nvDev;
                    ComPtr<ID3D11DeviceContext> nvCtx;
                    if (SUCCEEDED(factory->EnumAdapters1(adp.index, &nvAdp)) &&
                        SUCCEEDED(D3D11CreateDevice(nvAdp.Get(), D3D_DRIVER_TYPE_UNKNOWN, nullptr, devFlags, levels, 2, D3D11_SDK_VERSION, &nvDev, nullptr, &nvCtx))) {
                        Shutdown();
                        m_device = nvDev;
                        m_ctx = nvCtx;
                        m_device.As(&m_videoDevice);
                        m_ctx.As(&m_videoCtx);
                        m_ctx.As(&m_ctx1);
                        ComPtr<ID3D10Multithread> nvMt;
                        if (SUCCEEDED(m_device.As(&nvMt)) && nvMt) nvMt->SetMultithreadProtected(TRUE);
                        DXGI_ADAPTER_DESC1 nvDesc{};
                        nvAdp->GetDesc1(&nvDesc);
                        adpDesc = nvDesc;
                        m_adapterName = WideToUtf8(nvDesc.Description);
                        preferredVendor = "nvidia";
                        if (InitGdiCapture()) {
                            capW = m_gdiW;
                            capH = m_gdiH;
                            m_captureBackend = "GDI_D3D11";
                        }
                    }
                    break;
                }
            }
        }

        m_srcW = capW;
        m_srcH = capH;
        m_outW = (m_cfg.width > 0) ? std::max(64, m_cfg.width & ~1) : std::max(64, capW & ~1);
        m_outH = (m_cfg.height > 0) ? std::max(64, m_cfg.height & ~1) : std::max(64, capH & ~1);

        // 4. Create ID3D11VideoProcessor (BGRA VRAM -> NV12 Ring Buffer VRAM)
        if (!InitVideoProcessor(m_srcW, m_srcH, m_outW, m_outH, errOut)) {
            return false;
        }

        // 5. Try direct zero-copy nvEncodeAPI64.dll on NVIDIA GPUs first (same-GPU ARGB/NV12 or Optimus cross-adapter); otherwise Hardware/SW MFT
        m_usingDirectNvenc = false;
        m_usingDirectArgb = false;
        m_usingCrossAdapterNvenc = false;
        if (adpDesc.VendorId == 0x10DE) {
            std::string nvErr;
            if (m_srcW == m_outW && m_srcH == m_outH && InitBgraRing(m_outW, m_outH)) {
                ID3D11Texture2D* bgraPtrs[RING_SLOTS]{};
                for (int i = 0; i < RING_SLOTS; ++i) bgraPtrs[i] = m_bgraRing[i].Get();
                if (m_nvenc.Init(m_device.Get(), m_reqCodec, m_outW, m_outH, m_cfg.fps, m_cfg.bitrate_mbps, bgraPtrs, RING_SLOTS, nvErr, NV_ENC_BUFFER_FORMAT_ARGB)) {
                    m_usingDirectArgb = true;
                    m_usingDirectNvenc = true;
                    m_hardware = true;
                    m_encoderName = "nvenc_" + m_reqCodec + "_d3d11";
                    m_initialized = true;
                    return true;
                }
                for (int i = 0; i < RING_SLOTS; ++i) m_bgraRing[i].Reset();
            }
            ID3D11Texture2D* ringPtrs[RING_SLOTS]{};
            for (int i = 0; i < RING_SLOTS; ++i) ringPtrs[i] = m_nv12Ring[i].Get();
            if (m_nvenc.Init(m_device.Get(), m_reqCodec, m_outW, m_outH, m_cfg.fps, m_cfg.bitrate_mbps, ringPtrs, RING_SLOTS, nvErr)) {
                m_usingDirectNvenc = true;
                m_hardware = true;
                m_encoderName = "nvenc_" + m_reqCodec + "_d3d11";
                m_initialized = true;
                return true;
            }
        } else if (m_cfg.source != "gpu_surface") {
            // Optimus cross-adapter bridge: capture/VP on iGPU (m_device) -> staging NV12 copy -> discrete NVIDIA NVENC (m_encDevice)
            for (const auto& adp : adapters) {
                if (adp.vendor_id != 0x10DE) continue;
                ComPtr<IDXGIAdapter1> nvAdp;
                if (FAILED(factory->EnumAdapters1(adp.index, &nvAdp)) || !nvAdp) break;
                ComPtr<ID3D11Device> encDev;
                ComPtr<ID3D11DeviceContext> encCtx;
                if (FAILED(D3D11CreateDevice(
                        nvAdp.Get(),
                        D3D_DRIVER_TYPE_UNKNOWN,
                        nullptr,
                        devFlags,
                        levels,
                        2,
                        D3D11_SDK_VERSION,
                        &encDev,
                        nullptr,
                        &encCtx))) {
                    break;
                }
                ComPtr<ID3D10Multithread> encMt;
                if (SUCCEEDED(encDev.As(&encMt)) && encMt) {
                    encMt->SetMultithreadProtected(TRUE);
                }
                DXGI_ADAPTER_DESC1 nvDesc{};
                nvAdp->GetDesc1(&nvDesc);
                std::string nvAdapterName = WideToUtf8(nvDesc.Description);
                if (nvAdapterName.empty()) nvAdapterName = adp.name;

                m_encDevice = encDev;
                m_encCtx = encCtx;
                std::string nvErr;
                if (InitCrossAdapterNvencResources(m_outW, m_outH, nvErr)) {
                    m_usingCrossAdapterNvenc = true;
                    m_usingDirectNvenc = true;
                    m_hardware = true;
                    m_encoderName = "nvenc_" + m_reqCodec + "_d3d11";
                    m_adapterName = nvAdapterName;
                    m_initialized = true;
                    if (m_cfg.source == "dxgi") {
                        StartCrossProducerThread();
                    }
                    return true;
                }
                ReleaseCrossAdapterResources();
                break;
            }
        }
        if (!InitEncoderMft(preferredVendor, errOut)) {
            return false;
        }

        m_initialized = true;
        return true;
    }

    bool AcquireAndEncodeFrame(
        uint64_t ptsUs,
        bool forceKeyframe,
        bool mutateSurface,
        bool workSkipIfStatic,
        EncodedAccessUnit& outUnit,
        bool& outSkippedStatic
    ) {
        outSkippedStatic = false;
        if (!m_initialized) return false;

        if (m_crossProdActive) {
            if (m_crossResUpdatePending.exchange(false)) {
                int nw = m_crossResNewSrcW.load();
                int nh = m_crossResNewSrcH.load();
                StopCrossProducerThread();
                if (!HandleSourceResolutionChange(nw, nh)) {
                    return false;
                }
                StartCrossProducerThread();
            }
            if (m_latestReadyEncSlot.load() < 0) {
                std::unique_lock<std::mutex> lk(m_crossFirstMtx);
                m_crossFirstCv.wait_for(lk, std::chrono::milliseconds(1500), [&]() {
                    return m_latestReadyEncSlot.load() >= 0 || m_crossProdFailed.load() || m_crossProdStop.load();
                });
            }
            int encSlot = m_latestReadyEncSlot.load();
            if (encSlot < 0 || m_crossProdFailed.load()) return false;

            uint64_t curSeq = m_crossFrameSeq.load();
            bool changed = (curSeq != m_lastEncodedCrossSeq);
            if (workSkipIfStatic && !changed && !forceKeyframe) {
                outSkippedStatic = true;
                return true;
            }

            auto tEnc0 = std::chrono::steady_clock::now();
            m_encodingSlot.store(encSlot);
            bool ok = m_nvenc.EncodeSlot(encSlot, ptsUs, forceKeyframe, outUnit);
            m_encodingSlot.store(-1);
            if (!ok) {
                if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "Async Cross-adapter Nvenc EncodeSlot failed\n"); }
                return false;
            }
            m_lastEncodedCrossSeq = curSeq;
            auto tEnc1 = std::chrono::steady_clock::now();

            outUnit.codec_id = CodecId();
            outUnit.width = static_cast<uint16_t>(m_outW);
            outUnit.height = static_cast<uint16_t>(m_outH);
            outUnit.pts_us = ptsUs;
            outUnit.capture_us = m_lastCrossCapUs.load();
            outUnit.encode_us = static_cast<uint32_t>(
                std::chrono::duration_cast<std::chrono::microseconds>(tEnc1 - tEnc0).count()
            );
            outUnit.adaptive_idle = false;
            return !outUnit.data.empty();
        }

        auto tCap0 = std::chrono::steady_clock::now();
        ComPtr<ID3D11Texture2D> srcTex;
        bool frameChanged = true;

        if (m_captureBackend == "GPU_SURFACE" || m_captureBackend == "CROSS_GPU_SURFACE") {
            if (mutateSurface) {
                MutateSyntheticGpuSurface();
                frameChanged = true;
            } else {
                frameChanged = false;
            }
            srcTex = m_syntheticTex;
        } else if (m_captureBackend == "DXGI") {
            if (!GrabDxgiTexture(srcTex, frameChanged)) {
                // 3D games entering fullscreen or flipping swapchain return DXGI_ERROR_ACCESS_LOST:
                // yield briefly and try immediate DXGI reacquisition before falling back to GDI_D3D11.
                Sleep(12);
                if (!(TryReacquireDxgiDuplication() && GrabDxgiTexture(srcTex, frameChanged))) {
                    m_dupl.Reset();
                    m_lastDxgiCopyTex.Reset();
                    m_cachedInputView.Reset();
                    m_lastInputViewTex = nullptr;
                    m_wantDxgiRecovery = true;
                    m_lastDxgiRetry = std::chrono::steady_clock::now();
                    if (InitGdiCapture()) {
                        m_captureBackend = "GDI_D3D11";
                        if (!GrabGdiTexture(srcTex, frameChanged)) return false;
                    } else {
                        return false;
                    }
                }
            }
        } else {
            if (m_captureBackend == "GDI_D3D11" && m_wantDxgiRecovery && m_cfg.source == "dxgi") {
                auto now = std::chrono::steady_clock::now();
                if (std::chrono::duration<double>(now - m_lastDxgiRetry).count() >= 2.0) {
                    m_lastDxgiRetry = now;
                    if (TryReacquireDxgiDuplication()) {
                        if (!GrabDxgiTexture(srcTex, frameChanged)) {
                            m_dupl.Reset();
                            m_lastDxgiCopyTex.Reset();
                            m_cachedInputView.Reset();
                            m_lastInputViewTex = nullptr;
                            m_captureBackend = "GDI_D3D11";
                            m_wantDxgiRecovery = true;
                        }
                    }
                }
            }
            if (m_captureBackend != "DXGI") {
                if (!GrabGdiTexture(srcTex, frameChanged)) return false;
            }
        }

        auto tCap1 = std::chrono::steady_clock::now();
        uint32_t capUs = static_cast<uint32_t>(
            std::chrono::duration_cast<std::chrono::microseconds>(tCap1 - tCap0).count()
        );

        if (workSkipIfStatic && !frameChanged && !forceKeyframe) {
            outSkippedStatic = true;
            return true;
        }

        // Re-check source resolution if DXGI mode changed dynamically
        D3D11_TEXTURE2D_DESC srcDesc{};
        srcTex->GetDesc(&srcDesc);
        if (static_cast<int>(srcDesc.Width) != m_srcW || static_cast<int>(srcDesc.Height) != m_srcH) {
            if (!HandleSourceResolutionChange(static_cast<int>(srcDesc.Width), static_cast<int>(srcDesc.Height))) {
                return false;
            }
        }

        auto tEnc0 = std::chrono::steady_clock::now();

        if (m_usingCrossAdapterNvenc && m_captureBackend == "DXGI" && !frameChanged && m_hasUploadedCrossFrame) {
            if (m_crossPendingUpload) {
                int slot = m_ringIdx;
                int pendingCross = m_crossWriteIdx ^ 1;
                if (!m_crossStagingNv12[pendingCross] || !m_encNv12Ring[slot] || !m_encCtx) {
                    return false;
                }
                D3D11_MAPPED_SUBRESOURCE srcMap{};
                HRESULT mapHr = m_ctx->Map(m_crossStagingNv12[pendingCross].Get(), 0, D3D11_MAP_READ, D3D11_MAP_FLAG_DO_NOT_WAIT, &srcMap);
                if (mapHr == DXGI_ERROR_WAS_STILL_DRAWING) {
                    if (!m_nvenc.EncodeSlot(m_lastCrossEncSlot, ptsUs, forceKeyframe, outUnit)) {
                        if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "Cross-adapter busy Nvenc EncodeSlot failed\n"); }
                        return false;
                    }
                } else if (FAILED(mapHr) || !srcMap.pData) {
                    return false;
                } else {
                    m_ringIdx = (m_ringIdx + 1) % RING_SLOTS;
                    m_encCtx->UpdateSubresource(m_encNv12Ring[slot].Get(), 0, nullptr, srcMap.pData, srcMap.RowPitch, 0);
                    m_ctx->Unmap(m_crossStagingNv12[pendingCross].Get(), 0);
                    if (!m_nvenc.EncodeSlot(slot, ptsUs, forceKeyframe, outUnit)) {
                        if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "Cross-adapter pending Nvenc EncodeSlot failed\n"); }
                        return false;
                    }
                    m_crossPendingUpload = false;
                    m_lastCrossEncSlot = slot;
                }
            } else {
                if (!m_nvenc.EncodeSlot(m_lastCrossEncSlot, ptsUs, forceKeyframe, outUnit)) {
                    if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "Cross-adapter cached Nvenc EncodeSlot failed\n"); }
                    return false;
                }
            }
            auto tEnc1 = std::chrono::steady_clock::now();
            outUnit.codec_id = CodecId();
            outUnit.width = static_cast<uint16_t>(m_outW);
            outUnit.height = static_cast<uint16_t>(m_outH);
            outUnit.pts_us = ptsUs;
            outUnit.capture_us = capUs;
            outUnit.encode_us = static_cast<uint32_t>(std::chrono::duration_cast<std::chrono::microseconds>(tEnc1 - tEnc0).count());
            outUnit.adaptive_idle = false;
            return !outUnit.data.empty();
        }

        int slot = m_ringIdx;
        m_ringIdx = (m_ringIdx + 1) % RING_SLOTS;

        if (m_usingDirectArgb) {
            if (!m_bgraRing[slot]) return false;
            m_ctx->CopyResource(m_bgraRing[slot].Get(), srcTex.Get());
            if (!m_nvenc.EncodeSlot(slot, ptsUs, forceKeyframe, outUnit)) {
                if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "Nvenc ARGB EncodeSlot failed\n"); }
                return false;
            }
            auto tEnc1 = std::chrono::steady_clock::now();
            outUnit.codec_id = CodecId();
            outUnit.width = static_cast<uint16_t>(m_outW);
            outUnit.height = static_cast<uint16_t>(m_outH);
            outUnit.pts_us = ptsUs;
            outUnit.capture_us = capUs;
            outUnit.encode_us = static_cast<uint32_t>(std::chrono::duration_cast<std::chrono::microseconds>(tEnc1 - tEnc0).count());
            outUnit.adaptive_idle = false;
            return !outUnit.data.empty();
        }

        if (m_usingCrossAdapterNvenc) {
            const int writeCross = m_crossWriteIdx & 1;
            const int readCross = writeCross ^ 1;
            if (!m_crossStagingNv12[writeCross] || !m_crossStagingNv12[readCross] ||
                !m_nv12Ring[writeCross] || !m_nv12OutViews[writeCross] ||
                !m_encNv12Ring[slot] || !m_encCtx) {
                return false;
            }

            const bool usePipelined = m_hasCrossStaged;
            if (usePipelined) {
                // Non-blocking Map of previously-staged readCross BEFORE submitting new Intel VP+Copy work
                D3D11_MAPPED_SUBRESOURCE srcMap{};
                HRESULT mapHr = m_ctx->Map(m_crossStagingNv12[readCross].Get(), 0, D3D11_MAP_READ, D3D11_MAP_FLAG_DO_NOT_WAIT, &srcMap);
                if (mapHr == DXGI_ERROR_WAS_STILL_DRAWING && m_hasUploadedCrossFrame) {
                    // Intel UHD is temporarily busy (e.g. Edge WebGL2): reuse last NVENC slot without stalling or piling up VP queue
                    m_ringIdx = slot; // restore unused ring slot index
                    if (!m_nvenc.EncodeSlot(m_lastCrossEncSlot, ptsUs, forceKeyframe, outUnit)) {
                        if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "Cross-adapter busy Nvenc EncodeSlot failed\n"); }
                        return false;
                    }
                    auto tEnc1 = std::chrono::steady_clock::now();
                    outUnit.codec_id = CodecId();
                    outUnit.width = static_cast<uint16_t>(m_outW);
                    outUnit.height = static_cast<uint16_t>(m_outH);
                    outUnit.pts_us = ptsUs;
                    outUnit.capture_us = capUs;
                    outUnit.encode_us = static_cast<uint32_t>(std::chrono::duration_cast<std::chrono::microseconds>(tEnc1 - tEnc0).count());
                    outUnit.adaptive_idle = false;
                    return !outUnit.data.empty();
                }
                if (mapHr == DXGI_ERROR_WAS_STILL_DRAWING) {
                    mapHr = m_ctx->Map(m_crossStagingNv12[readCross].Get(), 0, D3D11_MAP_READ, 0, &srcMap);
                }
                if (FAILED(mapHr) || !srcMap.pData) {
                    return false;
                }
                m_encCtx->UpdateSubresource(m_encNv12Ring[slot].Get(), 0, nullptr, srcMap.pData, srcMap.RowPitch, 0);
                m_ctx->Unmap(m_crossStagingNv12[readCross].Get(), 0);
            }

            // Submit Intel VideoProcessorBlt -> crossStaging[writeCross]
            ComPtr<ID3D11VideoProcessorInputView> inView;
            if (srcTex.Get() == m_lastInputViewTex && m_cachedInputView) {
                inView = m_cachedInputView;
            } else {
                D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC ivd{};
                ivd.FourCC = 0;
                ivd.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
                ivd.Texture2D.MipSlice = 0;
                ivd.Texture2D.ArraySlice = 0;
                if (FAILED(m_videoDevice->CreateVideoProcessorInputView(srcTex.Get(), m_vpEnum.Get(), &ivd, &inView))) {
                    if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "CreateVideoProcessorInputView failed\n"); }
                    return false;
                }
                m_lastInputViewTex = srcTex.Get();
                m_cachedInputView = inView;
            }

            D3D11_VIDEO_PROCESSOR_STREAM stream{};
            stream.Enable = TRUE;
            stream.pInputSurface = inView.Get();

            HRESULT hr = m_videoCtx->VideoProcessorBlt(
                m_videoProc.Get(),
                m_nv12OutViews[writeCross].Get(),
                0,
                1,
                &stream
            );
            if (FAILED(hr)) {
                if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "VideoProcessorBlt failed: 0x%08X\n", static_cast<unsigned>(hr)); }
                return false;
            }

            m_ctx->CopyResource(m_crossStagingNv12[writeCross].Get(), m_nv12Ring[writeCross].Get());
            m_ctx->Flush();

            if (!usePipelined) {
                D3D11_MAPPED_SUBRESOURCE srcMap{};
                if (FAILED(m_ctx->Map(m_crossStagingNv12[writeCross].Get(), 0, D3D11_MAP_READ, 0, &srcMap)) || !srcMap.pData) {
                    return false;
                }
                m_encCtx->UpdateSubresource(m_encNv12Ring[slot].Get(), 0, nullptr, srcMap.pData, srcMap.RowPitch, 0);
                m_ctx->Unmap(m_crossStagingNv12[writeCross].Get(), 0);
            }

            if (!m_nvenc.EncodeSlot(slot, ptsUs, forceKeyframe, outUnit)) {
                if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "Cross-adapter Nvenc EncodeSlot failed\n"); }
                return false;
            }
            m_hasCrossStaged = true;
            m_crossPendingUpload = usePipelined;
            m_crossWriteIdx = writeCross ^ 1;
            m_lastCrossEncSlot = slot;
            m_hasUploadedCrossFrame = true;

            auto tEnc1 = std::chrono::steady_clock::now();
            outUnit.codec_id = CodecId();
            outUnit.width = static_cast<uint16_t>(m_outW);
            outUnit.height = static_cast<uint16_t>(m_outH);
            outUnit.pts_us = ptsUs;
            outUnit.capture_us = capUs;
            outUnit.encode_us = static_cast<uint32_t>(std::chrono::duration_cast<std::chrono::microseconds>(tEnc1 - tEnc0).count());
            outUnit.adaptive_idle = false;
            return !outUnit.data.empty();
        }

        // Run ID3D11VideoProcessor BGRA -> NV12 inside VRAM (ring slot)
        ComPtr<ID3D11VideoProcessorInputView> inView;
        if (srcTex.Get() == m_lastInputViewTex && m_cachedInputView) {
            inView = m_cachedInputView;
        } else {
            D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC ivd{};
            ivd.FourCC = 0;
            ivd.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
            ivd.Texture2D.MipSlice = 0;
            ivd.Texture2D.ArraySlice = 0;
            if (FAILED(m_videoDevice->CreateVideoProcessorInputView(srcTex.Get(), m_vpEnum.Get(), &ivd, &inView))) {
                if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "CreateVideoProcessorInputView failed\n"); }
                return false;
            }
            m_lastInputViewTex = srcTex.Get();
            m_cachedInputView = inView;
        }

        D3D11_VIDEO_PROCESSOR_STREAM stream{};
        stream.Enable = TRUE;
        stream.pInputSurface = inView.Get();

        HRESULT hr = m_videoCtx->VideoProcessorBlt(
            m_videoProc.Get(),
            m_nv12OutViews[slot].Get(),
            0,
            1,
            &stream
        );

        if (FAILED(hr)) {
            if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "VideoProcessorBlt failed: 0x%08X\n", static_cast<unsigned>(hr)); }
            return false;
        }

        if (m_usingDirectNvenc) {
            if (!m_nvenc.EncodeSlot(slot, ptsUs, forceKeyframe, outUnit)) {
                if (!m_errLogged) { m_errLogged = true; std::fprintf(stderr, "Nvenc EncodeSlot failed\n"); }
                return false;
            }
        } else {
            // Wrap VRAM NV12 texture in IMFSample via MFCreateDXGISurfaceBuffer (ZERO CPU COPY!)
            ComPtr<IMFMediaBuffer> dxgiBuf;
            hr = MFCreateDXGISurfaceBuffer(__uuidof(ID3D11Texture2D), m_nv12Ring[slot].Get(), 0, FALSE, &dxgiBuf);
            if (FAILED(hr)) return false;

            ComPtr<IMFSample> inSample;
            if (FAILED(MFCreateSample(&inSample))) return false;
            if (FAILED(inSample->AddBuffer(dxgiBuf.Get()))) return false;

            LONGLONG mfPts = static_cast<LONGLONG>(ptsUs * 10ULL); // 100ns units
            LONGLONG mfDur = static_cast<LONGLONG>(10000000ULL / static_cast<uint64_t>(std::max(1, m_cfg.fps)));
            inSample->SetSampleTime(mfPts);
            inSample->SetSampleDuration(mfDur);

            if (forceKeyframe && m_codecApi) {
                VARIANT v{};
                v.vt = VT_UI4;
                v.ulVal = 1;
                m_codecApi->SetValue(&CODECAPI_AVEncVideoForceKeyFrame, &v);
            }

            if (!PushSampleAndDrainOutput(inSample.Get(), outUnit)) {
                return false;
            }
        }

        auto tEnc1 = std::chrono::steady_clock::now();
        uint32_t encUs = static_cast<uint32_t>(
            std::chrono::duration_cast<std::chrono::microseconds>(tEnc1 - tEnc0).count()
        );

        outUnit.codec_id = CodecId();
        outUnit.width = static_cast<uint16_t>(m_outW);
        outUnit.height = static_cast<uint16_t>(m_outH);
        outUnit.pts_us = ptsUs;
        outUnit.capture_us = capUs;
        outUnit.encode_us = encUs;
        outUnit.adaptive_idle = false;
        return !outUnit.data.empty();
    }

    const std::string& EncoderName() const { return m_encoderName; }
    const std::string& AdapterName() const { return m_adapterName; }
    std::string CaptureBackend() const {
        std::lock_guard<std::mutex> lk(m_backendMtx);
        return m_captureBackend;
    }
    const std::string& ActiveCodec() const { return m_reqCodec; }
    bool IsHardware() const { return m_hardware; }
    int OutWidth() const { return m_outW; }
    int OutHeight() const { return m_outH; }

    bool UpdateBitrate(int bitrateMbps) {
        if (!m_initialized) return false;
        int clamped = std::max(2, std::min(120, bitrateMbps));
        m_cfg.bitrate_mbps = clamped;
        if (m_usingDirectNvenc) {
            return m_nvenc.UpdateBitrate(clamped);
        }
        if (m_codecApi) {
            uint32_t bps = static_cast<uint32_t>(std::min<int64_t>(120000000, int64_t(clamped) * 1000000LL));
            VARIANT vMean{}; vMean.vt = VT_UI4; vMean.ulVal = bps;
            HRESULT hr = m_codecApi->SetValue(&CODECAPI_AVEncCommonMeanBitRate, &vMean);
            VARIANT vMax{}; vMax.vt = VT_UI4; vMax.ulVal = bps;
            m_codecApi->SetValue(&CODECAPI_AVEncCommonMaxBitRate, &vMax);
            return SUCCEEDED(hr);
        }
        return false;
    }

    bool UpdateFrameRate(int fps) {
        if (!m_initialized) return false;
        int prevFps = m_cfg.fps;
        int clamped = std::max(1, std::min(240, fps));
        m_cfg.fps = clamped;
        m_crossTargetFps.store(clamped);
        if (m_usingDirectNvenc) {
            return m_nvenc.UpdateFrameRateAndBitrate(clamped, m_cfg.bitrate_mbps);
        }
        if (m_codecApi) {
            VARIANT vGop{}; vGop.vt = VT_UI4; vGop.ulVal = static_cast<uint32_t>(std::max(30, clamped * 2));
            m_codecApi->SetValue(&CODECAPI_AVEncMPVGOPSize, &vGop);
        }
        // MFT frame rate is baked into SetInputType/SetOutputType; re-init if changed significantly
        if (std::abs(clamped - prevFps) > 10) {
            return false;
        }
        return true;
    }

    void Shutdown() {
        m_initialized = false;
        StopCrossProducerThread();
        m_usingDirectNvenc = false;
        m_usingDirectArgb = false;
        m_usingCrossAdapterNvenc = false;
        m_hasUploadedCrossFrame = false;
        m_lastCrossEncSlot = 0;
        m_wantDxgiRecovery = false;
        m_lastDxgiRetry = {};
        m_outputIdx = 0;
        m_adapter.Reset();
        ReleaseCrossAdapterResources();
        for (int i = 0; i < RING_SLOTS; ++i) {
            m_bgraRing[i].Reset();
        }
        m_encCtx.Reset();
        m_encDevice.Reset();
        if (m_mft) {
            m_mft->ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
            m_mft->ProcessMessage(MFT_MESSAGE_COMMAND_DRAIN, 0);
        }
        m_eventGen.Reset();
        m_codecApi.Reset();
        m_mft.Reset();
        m_dxgiMgr.Reset();
        m_cachedInputView.Reset();
        m_lastInputViewTex = nullptr;
        m_lastDxgiCopyTex.Reset();
        for (int i = 0; i < RING_SLOTS; ++i) {
            m_nv12OutViews[i].Reset();
            m_nv12Ring[i].Reset();
        }
        m_videoProc.Reset();
        m_vpEnum.Reset();
        m_syntheticRtv.Reset();
        m_syntheticTex.Reset();
        m_gdiTex.Reset();
        m_dupl.Reset();
        if (m_gdiDib) {
            DeleteObject(m_gdiDib);
            m_gdiDib = nullptr;
            m_gdiBits = nullptr;
        }
        if (m_gdiMemDc) {
            DeleteDC(m_gdiMemDc);
            m_gdiMemDc = nullptr;
        }
        if (m_gdiScreenDc) {
            ReleaseDC(nullptr, m_gdiScreenDc);
            m_gdiScreenDc = nullptr;
        }
        m_videoCtx.Reset();
        m_videoDevice.Reset();
        m_ctx1.Reset();
        m_ctx.Reset();
        m_device.Reset();
        m_seqHeader.clear();
        m_pendingNeedInput = 0;
    }

private:
    static constexpr int RING_SLOTS = 4;
    static constexpr int CROSS_SLOTS = 2;

    bool HandleSourceResolutionChange(int newSrcW, int newSrcH) {
        m_srcW = newSrcW;
        m_srcH = newSrcH;
        int newOutW = (m_cfg.width > 0) ? m_outW : std::max(64, m_srcW & ~1);
        int newOutH = (m_cfg.height > 0) ? m_outH : std::max(64, m_srcH & ~1);
        bool outChanged = (newOutW != m_outW || newOutH != m_outH);
        m_outW = newOutW;
        m_outH = newOutH;
        std::string vpErr;
        if (!InitVideoProcessor(m_srcW, m_srcH, m_outW, m_outH, vpErr)) {
            return false;
        }
        m_lastInputViewTex = nullptr;
        m_cachedInputView.Reset();
        if (m_usingCrossAdapterNvenc && outChanged) {
            m_hasUploadedCrossFrame = false;
            std::string nvErr;
            if (!InitCrossAdapterNvencResources(m_outW, m_outH, nvErr)) {
                ReleaseCrossAdapterResources();
                m_usingCrossAdapterNvenc = false;
                m_usingDirectNvenc = false;
                std::string mftErr;
                if (!InitEncoderMft("", mftErr)) {
                    return false;
                }
            }
        } else if (m_usingDirectNvenc && !m_usingCrossAdapterNvenc && outChanged) {
            m_usingDirectArgb = false;
            for (int i = 0; i < RING_SLOTS; ++i) m_bgraRing[i].Reset();
            std::string nvErr;
            if (m_srcW == m_outW && m_srcH == m_outH && InitBgraRing(m_outW, m_outH)) {
                ID3D11Texture2D* bgraPtrs[RING_SLOTS]{};
                for (int i = 0; i < RING_SLOTS; ++i) bgraPtrs[i] = m_bgraRing[i].Get();
                if (m_nvenc.Init(m_device.Get(), m_reqCodec, m_outW, m_outH, m_cfg.fps, m_cfg.bitrate_mbps, bgraPtrs, RING_SLOTS, nvErr, NV_ENC_BUFFER_FORMAT_ARGB)) {
                    m_usingDirectArgb = true;
                    return true;
                }
                for (int i = 0; i < RING_SLOTS; ++i) m_bgraRing[i].Reset();
            }
            ID3D11Texture2D* ringPtrs[RING_SLOTS]{};
            for (int i = 0; i < RING_SLOTS; ++i) ringPtrs[i] = m_nv12Ring[i].Get();
            if (!m_nvenc.Init(m_device.Get(), m_reqCodec, m_outW, m_outH, m_cfg.fps, m_cfg.bitrate_mbps, ringPtrs, RING_SLOTS, nvErr)) {
                m_usingDirectNvenc = false;
                std::string mftErr;
                if (!InitEncoderMft("", mftErr)) {
                    return false;
                }
            }
        }
        return true;
    }

    bool InitBgraRing(int outW, int outH) {
        if (!m_device) return false;
        D3D11_TEXTURE2D_DESC td{};
        td.Width = static_cast<UINT>(outW);
        td.Height = static_cast<UINT>(outH);
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
        for (int i = 0; i < RING_SLOTS; ++i) {
            m_bgraRing[i].Reset();
            if (FAILED(m_device->CreateTexture2D(&td, nullptr, &m_bgraRing[i])) || !m_bgraRing[i]) {
                for (int j = 0; j < RING_SLOTS; ++j) m_bgraRing[j].Reset();
                return false;
            }
        }
        return true;
    }

    bool TryReacquireDxgiDuplication() {
        if (!m_adapter || !m_device) return false;
        m_dupl.Reset();
        m_lastDxgiCopyTex.Reset();
        m_cachedInputView.Reset();
        m_lastInputViewTex = nullptr;

        ComPtr<IDXGIOutput> pOut;
        if (FAILED(m_adapter->EnumOutputs(m_outputIdx, &pOut)) || !pOut) {
            return false;
        }
        DXGI_OUTPUT_DESC od{};
        pOut->GetDesc(&od);
        ComPtr<IDXGIOutput1> pOut1;
        if (FAILED(pOut.As(&pOut1)) || !pOut1) {
            return false;
        }
        HRESULT hr = pOut1->DuplicateOutput(m_device.Get(), &m_dupl);
        if (FAILED(hr) || !m_dupl) {
            m_dupl.Reset();
            return false;
        }
        int newSrcW = std::max(64, static_cast<int>(od.DesktopCoordinates.right - od.DesktopCoordinates.left));
        int newSrcH = std::max(64, static_cast<int>(od.DesktopCoordinates.bottom - od.DesktopCoordinates.top));
        if (!m_crossProdActive && (newSrcW != m_srcW || newSrcH != m_srcH)) {
            if (!HandleSourceResolutionChange(newSrcW, newSrcH)) {
                m_dupl.Reset();
                return false;
            }
        }
        {
            std::lock_guard<std::mutex> lk(m_backendMtx);
            m_captureBackend = "DXGI";
        }
        m_wantDxgiRecovery = false;
        return true;
    }

    uint8_t CodecId() const {
        if (m_reqCodec == "hevc") return 2;
        if (m_reqCodec == "av1") return 3;
        return 1;
    }

    bool InitSyntheticSurface(int w, int h) {
        D3D11_TEXTURE2D_DESC td{};
        td.Width = static_cast<UINT>(w);
        td.Height = static_cast<UINT>(h);
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;

        // Initialize with non-uniform diagonal gradient in VRAM once
        std::vector<uint32_t> initBuf(static_cast<size_t>(w) * static_cast<size_t>(h));
        for (int y = 0; y < h; ++y) {
            uint32_t* row = initBuf.data() + static_cast<size_t>(y) * static_cast<size_t>(w);
            for (int x = 0; x < w; ++x) {
                uint8_t r = static_cast<uint8_t>((x * 255) / std::max(1, w));
                uint8_t g = static_cast<uint8_t>((y * 255) / std::max(1, h));
                uint8_t b = static_cast<uint8_t>(((x ^ y) >> 2) & 0xFF);
                row[x] = 0xFF000000u | (r << 16) | (g << 8) | b;
            }
        }
        D3D11_SUBRESOURCE_DATA srd{};
        srd.pSysMem = initBuf.data();
        srd.SysMemPitch = static_cast<UINT>(w * 4);
        if (FAILED(m_device->CreateTexture2D(&td, &srd, &m_syntheticTex))) return false;
        m_device->CreateRenderTargetView(m_syntheticTex.Get(), nullptr, &m_syntheticRtv);
        return true;
    }

    void MutateSyntheticGpuSurface() {
        ++m_frameCounter;
        if (m_ctx1 && m_syntheticRtv) {
            // Pure VRAM ClearView on small moving 96x96 rect: zero CPU upload!
            int x0 = static_cast<int>((m_frameCounter * 37) % static_cast<uint64_t>(std::max(1, m_srcW - 96)));
            int y0 = static_cast<int>((m_frameCounter * 23) % static_cast<uint64_t>(std::max(1, m_srcH - 96)));
            D3D11_RECT rect{ x0, y0, x0 + 96, y0 + 96 };
            float col[4] = {
                static_cast<float>((m_frameCounter * 19) & 0xFF) / 255.0f,
                static_cast<float>((m_frameCounter * 43) & 0xFF) / 255.0f,
                static_cast<float>((m_frameCounter * 71) & 0xFF) / 255.0f,
                1.0f
            };
            m_ctx1->ClearView(m_syntheticRtv.Get(), col, &rect, 1);
        } else if (m_syntheticTex) {
            D3D11_BOX box{ 0, 0, 0, 16, 16, 1 };
            uint32_t patch[256];
            uint32_t pix = 0xFF000000u | static_cast<uint32_t>((m_frameCounter * 0x010307u) & 0xFFFFFFu);
            std::fill(std::begin(patch), std::end(patch), pix);
            m_ctx->UpdateSubresource(m_syntheticTex.Get(), 0, &box, patch, 64, 0);
        }
    }

    bool InitLiveCapture(IDXGIAdapter1* pAdapter, UINT outputIdx, int& outW, int& outH) {
        ComPtr<IDXGIOutput> pOut;
        if (SUCCEEDED(pAdapter->EnumOutputs(outputIdx, &pOut))) {
            DXGI_OUTPUT_DESC od{};
            pOut->GetDesc(&od);
            outW = std::max(64, static_cast<int>(od.DesktopCoordinates.right - od.DesktopCoordinates.left));
            outH = std::max(64, static_cast<int>(od.DesktopCoordinates.bottom - od.DesktopCoordinates.top));
            ComPtr<IDXGIOutput1> pOut1;
            if (SUCCEEDED(pOut.As(&pOut1))) {
                HRESULT hr = pOut1->DuplicateOutput(m_device.Get(), &m_dupl);
                if (SUCCEEDED(hr) && m_dupl) {
                    m_captureBackend = "DXGI";
                    return true;
                }
            }
        }
        m_dupl.Reset();
        if (InitGdiCapture()) {
            outW = m_gdiW;
            outH = m_gdiH;
            m_captureBackend = "GDI_D3D11";
            return true;
        }
        return false;
    }

    bool GrabDxgiTexture(ComPtr<ID3D11Texture2D>& outTex, bool& outChanged) {
        if (!m_dupl) return false;
        outChanged = false;
        DXGI_OUTDUPL_FRAME_INFO info{};
        ComPtr<IDXGIResource> res;
        // Once frame 0 has been captured, poll non-blocking (0ms) so high-FPS loops (120/144/240) never burn 1ms per poll
        UINT waitMs = (m_lastDxgiCopyTex != nullptr) ? 0u : 1u;
        HRESULT hr = m_dupl->AcquireNextFrame(waitMs, &info, &res);
        if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
            if (m_lastDxgiCopyTex) {
                outTex = m_lastDxgiCopyTex;
                outChanged = false;
                return true;
            }
            // Retry slightly longer on frame 0
            hr = m_dupl->AcquireNextFrame(50, &info, &res);
            if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
                // Static desktop on frame 0: seed clean default texture once via one-shot GDI BitBlt
                if (SeedDxgiCopyFromGdi()) {
                    outTex = m_lastDxgiCopyTex;
                    outChanged = true;
                    return true;
                }
                return false;
            }
            if (FAILED(hr)) return false;
        } else if (FAILED(hr)) {
            return false;
        }

        ComPtr<ID3D11Texture2D> rawTex;
        HRESULT qiHr = res ? res.As(&rawTex) : E_FAIL;
        if (FAILED(qiHr) || !rawTex) {
            m_dupl->ReleaseFrame();
            return false;
        }

        D3D11_TEXTURE2D_DESC td{};
        rawTex->GetDesc(&td);
        bool firstFrame = !m_lastDxgiCopyTex;
        if (m_lastDxgiCopyTex) {
            D3D11_TEXTURE2D_DESC curDesc{};
            m_lastDxgiCopyTex->GetDesc(&curDesc);
            if (curDesc.Width != td.Width || curDesc.Height != td.Height || curDesc.Format != td.Format) {
                m_lastDxgiCopyTex.Reset();
                m_cachedInputView.Reset();
                m_lastInputViewTex = nullptr;
                firstFrame = true;
            }
        }
        if (!m_lastDxgiCopyTex) {
            D3D11_TEXTURE2D_DESC copyDesc{};
            copyDesc.Width = td.Width;
            copyDesc.Height = td.Height;
            copyDesc.MipLevels = 1;
            copyDesc.ArraySize = 1;
            copyDesc.Format = td.Format;
            copyDesc.SampleDesc.Count = 1;
            copyDesc.Usage = D3D11_USAGE_DEFAULT;
            copyDesc.BindFlags = D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET;
            copyDesc.MiscFlags = 0;
            copyDesc.CPUAccessFlags = 0;
            if (FAILED(m_device->CreateTexture2D(&copyDesc, nullptr, &m_lastDxgiCopyTex)) || !m_lastDxgiCopyTex) {
                m_dupl->ReleaseFrame();
                return false;
            }
            m_cachedInputView.Reset();
            m_lastInputViewTex = nullptr;
        }

        m_ctx->CopyResource(m_lastDxgiCopyTex.Get(), rawTex.Get());
        m_dupl->ReleaseFrame();
        outChanged = (info.AccumulatedFrames > 0) || firstFrame;
        outTex = m_lastDxgiCopyTex;
        return true;
    }

    bool SeedDxgiCopyFromGdi() {
        int gw = std::max(64, GetSystemMetrics(SM_CXSCREEN));
        int gh = std::max(64, GetSystemMetrics(SM_CYSCREEN));
        HDC sdc = GetDC(nullptr);
        if (!sdc) return false;
        HDC mdc = CreateCompatibleDC(sdc);
        if (!mdc) { ReleaseDC(nullptr, sdc); return false; }

        BITMAPINFO bmi{};
        bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bmi.bmiHeader.biWidth = gw;
        bmi.bmiHeader.biHeight = -gh;
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;
        void* bits = nullptr;
        HBITMAP dib = CreateDIBSection(mdc, &bmi, DIB_RGB_COLORS, &bits, nullptr, 0);
        if (!dib || !bits) {
            if (dib) DeleteObject(dib);
            DeleteDC(mdc);
            ReleaseDC(nullptr, sdc);
            return false;
        }
        HGDIOBJ oldObj = SelectObject(mdc, dib);
        BitBlt(mdc, 0, 0, gw, gh, sdc, 0, 0, SRCCOPY);

        D3D11_TEXTURE2D_DESC td{};
        td.Width = static_cast<UINT>(gw);
        td.Height = static_cast<UINT>(gh);
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET;
        ComPtr<ID3D11Texture2D> seeded;
        bool ok = SUCCEEDED(m_device->CreateTexture2D(&td, nullptr, &seeded)) && seeded;
        if (ok) {
            m_ctx->UpdateSubresource(seeded.Get(), 0, nullptr, bits, static_cast<UINT>(gw * 4), 0);
            m_lastDxgiCopyTex = seeded;
            m_cachedInputView.Reset();
            m_lastInputViewTex = nullptr;
        }
        SelectObject(mdc, oldObj);
        DeleteObject(dib);
        DeleteDC(mdc);
        ReleaseDC(nullptr, sdc);
        return ok;
    }

    bool InitGdiCapture() {
        m_gdiW = std::max(64, GetSystemMetrics(SM_CXSCREEN));
        m_gdiH = std::max(64, GetSystemMetrics(SM_CYSCREEN));
        if (!m_gdiScreenDc) m_gdiScreenDc = GetDC(nullptr);
        if (!m_gdiMemDc && m_gdiScreenDc) m_gdiMemDc = CreateCompatibleDC(m_gdiScreenDc);
        if (!m_gdiScreenDc || !m_gdiMemDc) return false;

        BITMAPINFO bmi{};
        bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bmi.bmiHeader.biWidth = m_gdiW;
        bmi.bmiHeader.biHeight = -m_gdiH; // top-down
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;
        if (m_gdiDib) DeleteObject(m_gdiDib);
        m_gdiDib = CreateDIBSection(m_gdiMemDc, &bmi, DIB_RGB_COLORS, &m_gdiBits, nullptr, 0);
        if (!m_gdiDib || !m_gdiBits) return false;
        SelectObject(m_gdiMemDc, m_gdiDib);

        D3D11_TEXTURE2D_DESC td{};
        td.Width = static_cast<UINT>(m_gdiW);
        td.Height = static_cast<UINT>(m_gdiH);
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
        if (FAILED(m_device->CreateTexture2D(&td, nullptr, &m_gdiTex))) return false;
        return true;
    }

    bool GrabGdiTexture(ComPtr<ID3D11Texture2D>& outTex, bool& outChanged) {
        if (!m_gdiScreenDc || !m_gdiMemDc || !m_gdiBits || !m_gdiTex) return false;
        BitBlt(m_gdiMemDc, 0, 0, m_gdiW, m_gdiH, m_gdiScreenDc, 0, 0, SRCCOPY);
        // Fast FNV-1a 64-bit sampled digest every 64 pixels
        uint64_t digest = 14695981039346656037ULL;
        const uint32_t* px = static_cast<const uint32_t*>(m_gdiBits);
        size_t total = static_cast<size_t>(m_gdiW) * static_cast<size_t>(m_gdiH);
        for (size_t i = 0; i < total; i += 64) {
            digest ^= px[i];
            digest *= 1099511628211ULL;
        }
        outChanged = (digest != m_lastGdiDigest);
        m_lastGdiDigest = digest;
        if (outChanged) {
            m_ctx->UpdateSubresource(m_gdiTex.Get(), 0, nullptr, m_gdiBits, static_cast<UINT>(m_gdiW * 4), 0);
        }
        outTex = m_gdiTex;
        return true;
    }

    bool InitVideoProcessor(int srcW, int srcH, int outW, int outH, std::string& errOut) {
        if (!m_videoDevice || !m_videoCtx) {
            errOut = "ID3D11VideoDevice/Context unavailable";
            return false;
        }
        m_videoProc.Reset();
        m_vpEnum.Reset();
        for (int i = 0; i < RING_SLOTS; ++i) {
            m_nv12OutViews[i].Reset();
            m_nv12Ring[i].Reset();
        }

        D3D11_VIDEO_PROCESSOR_CONTENT_DESC cdesc{};
        cdesc.InputFrameFormat = D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE;
        cdesc.InputWidth = static_cast<UINT>(srcW);
        cdesc.InputHeight = static_cast<UINT>(srcH);
        cdesc.OutputWidth = static_cast<UINT>(outW);
        cdesc.OutputHeight = static_cast<UINT>(outH);
        cdesc.Usage = D3D11_VIDEO_USAGE_OPTIMAL_SPEED;
        if (FAILED(m_videoDevice->CreateVideoProcessorEnumerator(&cdesc, &m_vpEnum))) {
            errOut = "CreateVideoProcessorEnumerator failed";
            return false;
        }
        if (FAILED(m_videoDevice->CreateVideoProcessor(m_vpEnum.Get(), 0, &m_videoProc))) {
            errOut = "CreateVideoProcessor failed";
            return false;
        }

        m_videoCtx->VideoProcessorSetStreamFrameFormat(m_videoProc.Get(), 0, D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE);
        RECT srect{ 0, 0, srcW, srcH };
        RECT drect{ 0, 0, outW, outH };
        m_videoCtx->VideoProcessorSetStreamSourceRect(m_videoProc.Get(), 0, TRUE, &srect);
        m_videoCtx->VideoProcessorSetStreamDestRect(m_videoProc.Get(), 0, TRUE, &drect);
        m_videoCtx->VideoProcessorSetOutputTargetRect(m_videoProc.Get(), TRUE, &drect);

        D3D11_VIDEO_PROCESSOR_COLOR_SPACE inCs{};
        inCs.Usage = 0;
        inCs.RGB_Range = 0;
        inCs.Nominal_Range = D3D11_VIDEO_PROCESSOR_NOMINAL_RANGE_0_255;
        m_videoCtx->VideoProcessorSetStreamColorSpace(m_videoProc.Get(), 0, &inCs);

        D3D11_VIDEO_PROCESSOR_COLOR_SPACE outCs{};
        outCs.Usage = 0;
        outCs.YCbCr_Matrix = (outH >= 720) ? 1 : 0; // BT.709 for HD/4K
        outCs.Nominal_Range = D3D11_VIDEO_PROCESSOR_NOMINAL_RANGE_16_235;
        m_videoCtx->VideoProcessorSetOutputColorSpace(m_videoProc.Get(), &outCs);

        D3D11_TEXTURE2D_DESC td{};
        td.Width = static_cast<UINT>(outW);
        td.Height = static_cast<UINT>(outH);
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_NV12;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;

        D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC ovd{};
        ovd.ViewDimension = D3D11_VPOV_DIMENSION_TEXTURE2D;
        ovd.Texture2D.MipSlice = 0;

        for (int i = 0; i < RING_SLOTS; ++i) {
            if (FAILED(m_device->CreateTexture2D(&td, nullptr, &m_nv12Ring[i]))) {
                errOut = "Failed to allocate VRAM NV12 ring texture";
                return false;
            }
            if (FAILED(m_videoDevice->CreateVideoProcessorOutputView(m_nv12Ring[i].Get(), m_vpEnum.Get(), &ovd, &m_nv12OutViews[i]))) {
                errOut = "CreateVideoProcessorOutputView failed";
                return false;
            }
        }
        return true;
    }

    bool InitEncoderMft(const std::string& preferredVendor, std::string& errOut) {
        UINT resetToken = 0;
        if (FAILED(MFCreateDXGIDeviceManager(&resetToken, &m_dxgiMgr))) {
            errOut = "MFCreateDXGIDeviceManager failed";
            return false;
        }
        if (FAILED(m_dxgiMgr->ResetDevice(m_device.Get(), resetToken))) {
            errOut = "IMFDXGIDeviceManager::ResetDevice failed";
            return false;
        }

        GUID targetGuid = MFVideoFormat_H264;
        if (m_reqCodec == "hevc") targetGuid = MFVideoFormat_HEVC;
        else if (m_reqCodec == "av1") targetGuid = MakeVideoSubtypeGuid(FCC_AV01);

        MFT_REGISTER_TYPE_INFO outInfo{ MFMediaType_Video, targetGuid };
        IMFActivate** ppActivate = nullptr;
        UINT32 count = 0;
        UINT32 flags = MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_SYNCMFT | MFT_ENUM_FLAG_ASYNCMFT | MFT_ENUM_FLAG_SORTANDFILTER;
        if (FAILED(MFTEnumEx(MFT_CATEGORY_VIDEO_ENCODER, flags, nullptr, &outInfo, &ppActivate, &count)) || count == 0) {
            errOut = "No encoder MFT found for requested codec";
            return false;
        }

        // Rank matching adapter vendor first, then other HW, then SW fallback
        struct CandidateIdx { UINT32 idx; int score; std::string name; bool hw; };
        std::vector<CandidateIdx> ranked;
        for (UINT32 i = 0; i < count; ++i) {
            WCHAR* fname = nullptr;
            UINT32 flen = 0;
            std::string name = "MFT";
            if (SUCCEEDED(ppActivate[i]->GetAllocatedString(MFT_FRIENDLY_NAME_Attribute, &fname, &flen)) && fname) {
                name = WideToUtf8(fname);
                CoTaskMemFree(fname);
            }
            std::string v = InferVendor(name);
            bool hw = (v == "nvidia" || v == "intel" || v == "amd");
            int sc = 100;
            if (!preferredVendor.empty() && v == preferredVendor) sc = 0;
            else if (hw) sc = VendorPriority(v);
            ranked.push_back({ i, sc, name, hw });
        }
        std::sort(ranked.begin(), ranked.end(), [](const CandidateIdx& a, const CandidateIdx& b) {
            return a.score < b.score;
        });

        bool activated = false;
        for (const auto& c : ranked) {
            ComPtr<IMFTransform> tryMft;
            if (FAILED(ppActivate[c.idx]->ActivateObject(IID_PPV_ARGS(&tryMft)))) continue;
            if (ConfigureMftInstance(tryMft.Get(), targetGuid, c.hw)) {
                m_mft = tryMft;
                m_encoderName = c.name;
                m_hardware = c.hw;
                activated = true;
                break;
            }
            tryMft.Reset();
        }

        for (UINT32 i = 0; i < count; ++i) ppActivate[i]->Release();
        CoTaskMemFree(ppActivate);

        if (!activated) {
            errOut = "Failed to initialize any hardware/software MFT for " + m_reqCodec;
            return false;
        }
        return true;
    }

    bool ConfigureMftInstance(IMFTransform* mft, const GUID& outSubtype, bool isHardware) {
        m_isAsyncMft = false;
        m_eventGen.Reset();
        m_codecApi.Reset();
        m_pendingNeedInput = 0;
        m_seqHeader.clear();

        ComPtr<IMFAttributes> attrs;
        if (SUCCEEDED(mft->GetAttributes(&attrs)) && attrs) {
            UINT32 asyncVal = 0;
            if (SUCCEEDED(attrs->GetUINT32(MF_TRANSFORM_ASYNC, &asyncVal)) && asyncVal != 0) {
                if (FAILED(attrs->SetUINT32(MF_TRANSFORM_ASYNC_UNLOCK, TRUE))) {
                    return false;
                }
                m_isAsyncMft = true;
            }
        }
        if (m_isAsyncMft) {
            if (FAILED(mft->QueryInterface(IID_PPV_ARGS(&m_eventGen)))) return false;
        }

        // Bind D3D11 manager (zero-copy VRAM surfaces) for hardware MFTs
        if (isHardware && m_dxgiMgr) {
            HRESULT hrMgr = mft->ProcessMessage(MFT_MESSAGE_SET_D3D_MANAGER, reinterpret_cast<ULONG_PTR>(m_dxgiMgr.Get()));
            if (FAILED(hrMgr)) {
                return false;
            }
        }

        ComPtr<IMFMediaType> outType;
        if (FAILED(MFCreateMediaType(&outType))) return false;
        outType->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
        outType->SetGUID(MF_MT_SUBTYPE, outSubtype);
        outType->SetUINT32(MF_MT_AVG_BITRATE, static_cast<UINT32>(std::min<int64_t>(120000000, int64_t(m_cfg.bitrate_mbps) * 1000000LL)));
        outType->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);
        MFSetAttributeSize(outType.Get(), MF_MT_FRAME_SIZE, static_cast<UINT32>(m_outW), static_cast<UINT32>(m_outH));
        MFSetAttributeRatio(outType.Get(), MF_MT_FRAME_RATE, static_cast<UINT32>(m_cfg.fps), 1);
        MFSetAttributeRatio(outType.Get(), MF_MT_PIXEL_ASPECT_RATIO, 1, 1);

        if (FAILED(mft->SetOutputType(0, outType.Get(), 0))) return false;

        // Pick NV12 input type from available types
        bool inSet = false;
        for (DWORD idx = 0;; ++idx) {
            ComPtr<IMFMediaType> availIn;
            HRESULT hrIn = mft->GetInputAvailableType(0, idx, &availIn);
            if (hrIn == MF_E_NO_MORE_TYPES || FAILED(hrIn)) break;
            GUID sub{};
            if (SUCCEEDED(availIn->GetGUID(MF_MT_SUBTYPE, &sub)) && sub == MFVideoFormat_NV12) {
                availIn->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);
                MFSetAttributeSize(availIn.Get(), MF_MT_FRAME_SIZE, static_cast<UINT32>(m_outW), static_cast<UINT32>(m_outH));
                MFSetAttributeRatio(availIn.Get(), MF_MT_FRAME_RATE, static_cast<UINT32>(m_cfg.fps), 1);
                MFSetAttributeRatio(availIn.Get(), MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
                if (SUCCEEDED(mft->SetInputType(0, availIn.Get(), 0))) {
                    inSet = true;
                    break;
                }
            }
        }
        if (!inSet) {
            ComPtr<IMFMediaType> inType;
            if (FAILED(MFCreateMediaType(&inType))) return false;
            inType->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
            inType->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_NV12);
            inType->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);
            MFSetAttributeSize(inType.Get(), MF_MT_FRAME_SIZE, static_cast<UINT32>(m_outW), static_cast<UINT32>(m_outH));
            MFSetAttributeRatio(inType.Get(), MF_MT_FRAME_RATE, static_cast<UINT32>(m_cfg.fps), 1);
            MFSetAttributeRatio(inType.Get(), MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
            if (FAILED(mft->SetInputType(0, inType.Get(), 0))) return false;
        }

        // Low-latency / Zero B-Frames / CBR tuning
        if (SUCCEEDED(mft->QueryInterface(IID_PPV_ARGS(&m_codecApi))) && m_codecApi) {
            auto setBool = [&](const GUID& g, bool val) {
                VARIANT v{}; v.vt = VT_BOOL; v.boolVal = val ? VARIANT_TRUE : VARIANT_FALSE;
                m_codecApi->SetValue(&g, &v);
            };
            auto setU32 = [&](const GUID& g, uint32_t val) {
                VARIANT v{}; v.vt = VT_UI4; v.ulVal = val;
                m_codecApi->SetValue(&g, &v);
            };
            setBool(CODECAPI_AVLowLatencyMode, true);
            setU32(CODECAPI_AVEncCommonRateControlMode, eAVEncCommonRateControlMode_CBR);
            uint32_t bps = static_cast<uint32_t>(std::min<int64_t>(120000000, int64_t(m_cfg.bitrate_mbps) * 1000000LL));
            setU32(CODECAPI_AVEncCommonMeanBitRate, bps);
            setU32(CODECAPI_AVEncCommonMaxBitRate, bps);
            setU32(CODECAPI_AVEncMPVDefaultBPictureCount, 0);
            setU32(CODECAPI_AVEncMPVGOPSize, static_cast<uint32_t>(std::max(30, m_cfg.fps * 2)));
            setU32(CODECAPI_AVEncCommonQualityVsSpeed, 0);
        }

        // Cache sequence header (SPS/PPS) if exposed in current output type
        ComPtr<IMFMediaType> curOut;
        if (SUCCEEDED(mft->GetOutputCurrentType(0, &curOut)) && curOut) {
            UINT32 hdrLen = 0;
            if (SUCCEEDED(curOut->GetBlobSize(MF_MT_MPEG_SEQUENCE_HEADER, &hdrLen)) && hdrLen > 0) {
                m_seqHeader.resize(hdrLen);
                if (FAILED(curOut->GetBlob(MF_MT_MPEG_SEQUENCE_HEADER, m_seqHeader.data(), hdrLen, nullptr))) {
                    m_seqHeader.clear();
                }
            }
        }

        HRESULT hrBeg = mft->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
        if (FAILED(hrBeg) && hrBeg != E_NOTIMPL) return false;
        HRESULT hrSt = mft->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
        if (FAILED(hrSt) && hrSt != E_NOTIMPL) return false;
        return true;
    }

    bool PullOneOutputSample(EncodedAccessUnit& outUnit) {
        MFT_OUTPUT_STREAM_INFO osi{};
        m_mft->GetOutputStreamInfo(0, &osi);
        bool mftAllocates = (osi.dwFlags & (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES)) != 0;

        MFT_OUTPUT_DATA_BUFFER odb{};
        odb.dwStreamID = 0;
        ComPtr<IMFSample> localSample;
        if (!mftAllocates) {
            if (FAILED(MFCreateSample(&localSample))) return false;
            ComPtr<IMFMediaBuffer> buf;
            DWORD cb = std::max<DWORD>(osi.cbSize, 1024 * 1024);
            if (FAILED(MFCreateMemoryBuffer(cb, &buf))) return false;
            localSample->AddBuffer(buf.Get());
            odb.pSample = localSample.Get();
        }

        DWORD status = 0;
        HRESULT hr = E_FAIL;
        ComPtr<IMFCollection> eventsGuard;
        ComPtr<IMFSample> sampleGuard;

        for (int attempt = 0; attempt < 3; ++attempt) {
            odb = {};
            odb.dwStreamID = 0;
            if (!mftAllocates) {
                localSample.Reset();
                if (FAILED(MFCreateSample(&localSample))) return false;
                ComPtr<IMFMediaBuffer> buf;
                DWORD cb = std::max<DWORD>(osi.cbSize, 1024 * 1024);
                if (FAILED(MFCreateMemoryBuffer(cb, &buf))) return false;
                localSample->AddBuffer(buf.Get());
                odb.pSample = localSample.Get();
            }

            status = 0;
            hr = m_mft->ProcessOutput(0, 1, &odb, &status);
            eventsGuard.Reset();
            if (odb.pEvents) eventsGuard.Attach(odb.pEvents);
            sampleGuard.Reset();
            if (mftAllocates && odb.pSample) sampleGuard.Attach(odb.pSample);

            if (hr == MF_E_TRANSFORM_STREAM_CHANGE) {
                ComPtr<IMFMediaType> newType;
                if (SUCCEEDED(m_mft->GetOutputAvailableType(0, 0, &newType)) && newType) {
                    m_mft->SetOutputType(0, newType.Get(), 0);
                    UINT32 hdrLen = 0;
                    if (SUCCEEDED(newType->GetBlobSize(MF_MT_MPEG_SEQUENCE_HEADER, &hdrLen)) && hdrLen > 0) {
                        m_seqHeader.resize(hdrLen);
                        if (FAILED(newType->GetBlob(MF_MT_MPEG_SEQUENCE_HEADER, m_seqHeader.data(), hdrLen, nullptr))) {
                            m_seqHeader.clear();
                        }
                    }
                }
                continue;
            }
            break;
        }
        if (FAILED(hr) || !odb.pSample) return false;

        UINT32 clean = 0;
        odb.pSample->GetUINT32(MFSampleExtension_CleanPoint, &clean);

        ComPtr<IMFMediaBuffer> contig;
        if (FAILED(odb.pSample->ConvertToContiguousBuffer(&contig)) || !contig) return false;

        BYTE* ptr = nullptr;
        DWORD curLen = 0;
        if (FAILED(contig->Lock(&ptr, nullptr, &curLen))) return false;

        bool isIdr = (clean != 0) || (m_reqCodec == "h264" && ContainsH264Idr(ptr, curLen));
        outUnit.is_keyframe = isIdr;

        // Prepend cached SPS/PPS on H.264 IDR if the driver omitted inline parameter sets
        if (m_reqCodec == "h264" && isIdr && !m_seqHeader.empty() && !ContainsH264Sps(ptr, curLen)) {
            outUnit.data.reserve(m_seqHeader.size() + curLen);
            outUnit.data.insert(outUnit.data.end(), m_seqHeader.begin(), m_seqHeader.end());
            outUnit.data.insert(outUnit.data.end(), ptr, ptr + curLen);
        } else {
            outUnit.data.assign(ptr, ptr + curLen);
        }

        contig->Unlock();
        return !outUnit.data.empty();
    }

    bool PushSampleAndDrainOutput(IMFSample* inSample, EncodedAccessUnit& outUnit) {
        if (!m_isAsyncMft) {
            if (FAILED(m_mft->ProcessInput(0, inSample, 0))) return false;
            return PullOneOutputSample(outUnit);
        }

        // Async Hardware MFT event loop
        while (m_pendingNeedInput <= 0) {
            ComPtr<IMFMediaEvent> ev;
            if (FAILED(m_eventGen->GetEvent(0, &ev)) || !ev) return false;
            MediaEventType met = MEUnknown;
            ev->GetType(&met);
            if (met == METransformNeedInput) {
                ++m_pendingNeedInput;
            } else if (met == METransformHaveOutput) {
                EncodedAccessUnit stale{};
                PullOneOutputSample(stale);
            }
        }

        if (FAILED(m_mft->ProcessInput(0, inSample, 0))) return false;
        --m_pendingNeedInput;

        // Wait for METransformHaveOutput for this exact frame (low latency: 1-in-1-out)
        for (int iter = 0; iter < 16; ++iter) {
            ComPtr<IMFMediaEvent> ev;
            if (FAILED(m_eventGen->GetEvent(0, &ev)) || !ev) return false;
            MediaEventType met = MEUnknown;
            ev->GetType(&met);
            if (met == METransformNeedInput) {
                ++m_pendingNeedInput;
            } else if (met == METransformHaveOutput) {
                if (PullOneOutputSample(outUnit)) {
                    return true;
                }
            }
        }
        return false;
    }

    StreamConfig m_cfg{};
    std::string m_reqCodec = "h264";
    std::string m_encoderName;
    std::string m_adapterName;
    std::string m_captureBackend = "DXGI";
    bool m_hardware = false;
    bool m_isAsyncMft = false;
    bool m_initialized = false;

    int m_srcW = 1920;
    int m_srcH = 1080;
    int m_outW = 1920;
    int m_outH = 1080;
    int m_ringIdx = 0;
    int m_pendingNeedInput = 0;
    uint64_t m_frameCounter = 0;

    ComPtr<ID3D11Device> m_device;
    ComPtr<ID3D11DeviceContext> m_ctx;
    ComPtr<ID3D11DeviceContext1> m_ctx1;
    ComPtr<ID3D11VideoDevice> m_videoDevice;
    ComPtr<ID3D11VideoContext> m_videoCtx;
    ComPtr<ID3D11VideoProcessorEnumerator> m_vpEnum;
    ComPtr<ID3D11VideoProcessor> m_videoProc;

    ComPtr<IDXGIAdapter1> m_adapter;
    UINT m_outputIdx = 0;
    std::chrono::steady_clock::time_point m_lastDxgiRetry{};
    bool m_wantDxgiRecovery = false;
    ComPtr<IDXGIOutputDuplication> m_dupl;
    ComPtr<ID3D11Texture2D> m_lastDxgiCopyTex;
    ComPtr<ID3D11Texture2D> m_syntheticTex;
    ComPtr<ID3D11RenderTargetView> m_syntheticRtv;

    ID3D11Texture2D* m_lastInputViewTex = nullptr;
    ComPtr<ID3D11VideoProcessorInputView> m_cachedInputView;

    ComPtr<ID3D11Texture2D> m_nv12Ring[RING_SLOTS];
    ComPtr<ID3D11VideoProcessorOutputView> m_nv12OutViews[RING_SLOTS];

    // GDI -> D3D11 fallback (used only when DXGI DuplicateOutput is blocked by Session 0 / UAC)
    HDC m_gdiScreenDc = nullptr;
    HDC m_gdiMemDc = nullptr;
    HBITMAP m_gdiDib = nullptr;
    void* m_gdiBits = nullptr;
    int m_gdiW = 0;
    int m_gdiH = 0;
    uint64_t m_lastGdiDigest = 0;
    ComPtr<ID3D11Texture2D> m_gdiTex;

    void StartCrossProducerThread() {
        StopCrossProducerThread();
        if (!m_usingCrossAdapterNvenc || m_cfg.source != "dxgi") return;
        m_crossProdStop.store(false);
        m_crossProdFailed.store(false);
        m_latestReadyEncSlot.store(-1);
        m_encodingSlot.store(-1);
        m_crossFrameSeq.store(0);
        m_lastEncodedCrossSeq = 0;
        m_lastCrossCapUs.store(0);
        m_crossResUpdatePending.store(false);
        m_crossResNewSrcW.store(0);
        m_crossResNewSrcH.store(0);
        m_crossTargetFps.store(std::max(1, std::min(240, m_cfg.fps)));
        m_crossProdActive = true;
        m_crossProdThread = std::thread([this]() { CrossProducerLoop(); });
    }

    void StopCrossProducerThread() {
        m_crossProdActive = false;
        m_crossProdStop.store(true);
        m_crossFirstCv.notify_all();
        if (m_crossProdThread.joinable()) {
            m_crossProdThread.join();
        }
        m_latestReadyEncSlot.store(-1);
        m_encodingSlot.store(-1);
    }

    void CrossProducerLoop() {
        int encWriteSlot = 0;
        bool firstPublished = false;
        auto startT = std::chrono::steady_clock::now();
        double nextDueSec = 0.0;
        int consecutiveGrabFails = 0;

        auto pickFreeEncSlot = [&](int curEnc, int curReady) -> int {
            int s = (encWriteSlot + 1) % RING_SLOTS;
            for (int k = 0; k < RING_SLOTS; ++k) {
                if (s != curEnc && s != curReady) {
                    encWriteSlot = s;
                    return s;
                }
                s = (s + 1) % RING_SLOTS;
            }
            encWriteSlot = (encWriteSlot + 1) % RING_SLOTS;
            return encWriteSlot;
        };

        auto publishStagingSlot = [&](int stagingIdx, bool countChange) -> bool {
            if (!m_crossStagingNv12[stagingIdx] || !m_encCtx) return false;
            D3D11_MAPPED_SUBRESOURCE srcMap{};
            HRESULT hr = m_ctx->Map(m_crossStagingNv12[stagingIdx].Get(), 0, D3D11_MAP_READ, 0, &srcMap);
            if (FAILED(hr) || !srcMap.pData) return false;

            int targetSlot = pickFreeEncSlot(m_encodingSlot.load(), m_latestReadyEncSlot.load());
            if (!m_encNv12Ring[targetSlot]) {
                m_ctx->Unmap(m_crossStagingNv12[stagingIdx].Get(), 0);
                return false;
            }
            m_encCtx->UpdateSubresource(m_encNv12Ring[targetSlot].Get(), 0, nullptr, srcMap.pData, srcMap.RowPitch, 0);
            m_encCtx->Flush();
            m_ctx->Unmap(m_crossStagingNv12[stagingIdx].Get(), 0);

            m_latestReadyEncSlot.store(targetSlot);
            if (countChange) m_crossFrameSeq.fetch_add(1);
            if (!firstPublished) {
                firstPublished = true;
                m_crossFirstCv.notify_all();
            }
            return true;
        };

        while (!m_crossProdStop.load()) {
            int fps = std::max(1, std::min(240, m_crossTargetFps.load()));
            double interval = 1.0 / static_cast<double>(fps);
            auto now = std::chrono::steady_clock::now();
            double elapsedSec = std::chrono::duration<double>(now - startT).count();
            if (firstPublished && elapsedSec < nextDueSec) {
                double remMs = (nextDueSec - elapsedSec) * 1000.0;
                PaceSleepOrYield(remMs, fps);
                continue;
            }

            auto tCap0 = std::chrono::steady_clock::now();
            ComPtr<ID3D11Texture2D> srcTex;
            bool frameChanged = true;
            bool grabOk = false;

            std::string curBackend = CaptureBackend();
            if (curBackend == "DXGI") {
                if (GrabDxgiTexture(srcTex, frameChanged)) {
                    grabOk = true;
                } else {
                    Sleep(12);
                    if (TryReacquireDxgiDuplication() && GrabDxgiTexture(srcTex, frameChanged)) {
                        grabOk = true;
                    } else {
                        m_dupl.Reset();
                        m_lastDxgiCopyTex.Reset();
                        m_cachedInputView.Reset();
                        m_lastInputViewTex = nullptr;
                        m_wantDxgiRecovery = true;
                        m_lastDxgiRetry = std::chrono::steady_clock::now();
                        if (InitGdiCapture()) {
                            {
                                std::lock_guard<std::mutex> lk(m_backendMtx);
                                m_captureBackend = "GDI_D3D11";
                            }
                            grabOk = GrabGdiTexture(srcTex, frameChanged);
                        }
                    }
                }
            } else {
                if (curBackend == "GDI_D3D11" && m_wantDxgiRecovery && m_cfg.source == "dxgi") {
                    auto rNow = std::chrono::steady_clock::now();
                    if (std::chrono::duration<double>(rNow - m_lastDxgiRetry).count() >= 2.0) {
                        m_lastDxgiRetry = rNow;
                        if (TryReacquireDxgiDuplication()) {
                            if (GrabDxgiTexture(srcTex, frameChanged)) {
                                grabOk = true;
                            } else {
                                m_dupl.Reset();
                                m_lastDxgiCopyTex.Reset();
                                m_cachedInputView.Reset();
                                m_lastInputViewTex = nullptr;
                                {
                                    std::lock_guard<std::mutex> lk(m_backendMtx);
                                    m_captureBackend = "GDI_D3D11";
                                }
                                m_wantDxgiRecovery = true;
                            }
                        }
                    }
                }
                if (!grabOk) {
                    grabOk = GrabGdiTexture(srcTex, frameChanged);
                }
            }

            if (!grabOk || !srcTex) {
                ++consecutiveGrabFails;
                if (consecutiveGrabFails >= 30 && !firstPublished) {
                    m_crossProdFailed.store(true);
                    m_crossFirstCv.notify_all();
                    break;
                }
                Sleep(2);
                continue;
            }
            consecutiveGrabFails = 0;

            auto tCap1 = std::chrono::steady_clock::now();
            m_lastCrossCapUs.store(static_cast<uint32_t>(
                std::chrono::duration_cast<std::chrono::microseconds>(tCap1 - tCap0).count()
            ));

            D3D11_TEXTURE2D_DESC srcDesc{};
            srcTex->GetDesc(&srcDesc);
            if (static_cast<int>(srcDesc.Width) != m_srcW || static_cast<int>(srcDesc.Height) != m_srcH) {
                int newSrcW = static_cast<int>(srcDesc.Width);
                int newSrcH = static_cast<int>(srcDesc.Height);
                int newOutW = (m_cfg.width > 0) ? m_outW : std::max(64, newSrcW & ~1);
                int newOutH = (m_cfg.height > 0) ? m_outH : std::max(64, newSrcH & ~1);
                if (newOutW != m_outW || newOutH != m_outH) {
                    m_crossResNewSrcW.store(newSrcW);
                    m_crossResNewSrcH.store(newSrcH);
                    m_crossResUpdatePending.store(true);
                    break;
                }
                m_srcW = newSrcW;
                m_srcH = newSrcH;
                std::string vpErr;
                if (!InitVideoProcessor(m_srcW, m_srcH, m_outW, m_outH, vpErr)) {
                    m_crossProdFailed.store(true);
                    m_crossFirstCv.notify_all();
                    break;
                }
                m_lastInputViewTex = nullptr;
                m_cachedInputView.Reset();
            }

            if (!frameChanged && firstPublished) {
                if (m_crossPendingUpload) {
                    int pendingIdx = m_crossWriteIdx ^ 1;
                    D3D11_MAPPED_SUBRESOURCE testMap{};
                    HRESULT thr = m_ctx->Map(m_crossStagingNv12[pendingIdx].Get(), 0, D3D11_MAP_READ, D3D11_MAP_FLAG_DO_NOT_WAIT, &testMap);
                    if (SUCCEEDED(thr)) {
                        int targetSlot = pickFreeEncSlot(m_encodingSlot.load(), m_latestReadyEncSlot.load());
                        if (m_encNv12Ring[targetSlot] && testMap.pData) {
                            m_encCtx->UpdateSubresource(m_encNv12Ring[targetSlot].Get(), 0, nullptr, testMap.pData, testMap.RowPitch, 0);
                            m_encCtx->Flush();
                            m_latestReadyEncSlot.store(targetSlot);
                            m_crossFrameSeq.fetch_add(1);
                        }
                        m_ctx->Unmap(m_crossStagingNv12[pendingIdx].Get(), 0);
                        m_crossPendingUpload = false;
                    }
                }
            } else {
                const int writeCross = m_crossWriteIdx & 1;
                const int readCross = writeCross ^ 1;
                if (m_hasCrossStaged) {
                    publishStagingSlot(readCross, true);
                }

                ComPtr<ID3D11VideoProcessorInputView> inView;
                if (srcTex.Get() == m_lastInputViewTex && m_cachedInputView) {
                    inView = m_cachedInputView;
                } else {
                    D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC ivd{};
                    ivd.FourCC = 0;
                    ivd.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
                    ivd.Texture2D.MipSlice = 0;
                    ivd.Texture2D.ArraySlice = 0;
                    if (SUCCEEDED(m_videoDevice->CreateVideoProcessorInputView(srcTex.Get(), m_vpEnum.Get(), &ivd, &inView))) {
                        m_lastInputViewTex = srcTex.Get();
                        m_cachedInputView = inView;
                    }
                }

                if (inView && m_nv12OutViews[writeCross] && m_nv12Ring[writeCross] && m_crossStagingNv12[writeCross]) {
                    D3D11_VIDEO_PROCESSOR_STREAM stream{};
                    stream.Enable = TRUE;
                    stream.pInputSurface = inView.Get();
                    if (SUCCEEDED(m_videoCtx->VideoProcessorBlt(m_videoProc.Get(), m_nv12OutViews[writeCross].Get(), 0, 1, &stream))) {
                        m_ctx->CopyResource(m_crossStagingNv12[writeCross].Get(), m_nv12Ring[writeCross].Get());
                        m_ctx->Flush();
                        if (!m_hasCrossStaged) {
                            if (publishStagingSlot(writeCross, true)) {
                                m_hasCrossStaged = true;
                                m_crossPendingUpload = false;
                                m_crossWriteIdx = writeCross ^ 1;
                            }
                        } else {
                            m_crossPendingUpload = true;
                            m_crossWriteIdx = writeCross ^ 1;
                        }
                    }
                }
            }

            auto tickNow = std::chrono::steady_clock::now();
            double nowElapsed = std::chrono::duration<double>(tickNow - startT).count();
            nextDueSec += interval;
            if (nextDueSec < nowElapsed - interval) nextDueSec = nowElapsed;
        }
    }

    void ReleaseCrossAdapterResources() {
        StopCrossProducerThread();
        m_hasUploadedCrossFrame = false;
        m_hasCrossStaged = false;
        m_crossPendingUpload = false;
        m_crossWriteIdx = 0;
        m_lastCrossEncSlot = 0;
        m_nvenc.Shutdown();
        for (int i = 0; i < RING_SLOTS; ++i) {
            m_encNv12Ring[i].Reset();
        }
        for (int i = 0; i < CROSS_SLOTS; ++i) {
            m_encUploadNv12[i].Reset();
            m_crossStagingNv12[i].Reset();
        }
    }

    bool InitCrossAdapterNvencResources(int outW, int outH, std::string& errOut) {
        if (!m_device || !m_encDevice) {
            errOut = "Missing D3D11 device for cross-adapter NVENC";
            return false;
        }
        ReleaseCrossAdapterResources();

        D3D11_TEXTURE2D_DESC stRead{};
        stRead.Width = static_cast<UINT>(outW);
        stRead.Height = static_cast<UINT>(outH);
        stRead.MipLevels = 1;
        stRead.ArraySize = 1;
        stRead.Format = DXGI_FORMAT_NV12;
        stRead.SampleDesc.Count = 1;
        stRead.Usage = D3D11_USAGE_STAGING;
        stRead.BindFlags = 0;
        stRead.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        stRead.MiscFlags = 0;

        for (int i = 0; i < CROSS_SLOTS; ++i) {
            if (FAILED(m_device->CreateTexture2D(&stRead, nullptr, &m_crossStagingNv12[i]))) {
                errOut = "Failed to create m_crossStagingNv12";
                ReleaseCrossAdapterResources();
                return false;
            }
        }

        D3D11_TEXTURE2D_DESC nvRingDesc{};
        nvRingDesc.Width = static_cast<UINT>(outW);
        nvRingDesc.Height = static_cast<UINT>(outH);
        nvRingDesc.MipLevels = 1;
        nvRingDesc.ArraySize = 1;
        nvRingDesc.Format = DXGI_FORMAT_NV12;
        nvRingDesc.SampleDesc.Count = 1;
        nvRingDesc.Usage = D3D11_USAGE_DEFAULT;
        nvRingDesc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;

        ID3D11Texture2D* encRingPtrs[RING_SLOTS]{};
        for (int i = 0; i < RING_SLOTS; ++i) {
            if (FAILED(m_encDevice->CreateTexture2D(&nvRingDesc, nullptr, &m_encNv12Ring[i]))) {
                errOut = "Failed to create m_encNv12Ring";
                ReleaseCrossAdapterResources();
                return false;
            }
            encRingPtrs[i] = m_encNv12Ring[i].Get();
        }

        if (!m_nvenc.Init(m_encDevice.Get(), m_reqCodec, outW, outH, m_cfg.fps, m_cfg.bitrate_mbps, encRingPtrs, RING_SLOTS, errOut)) {
            ReleaseCrossAdapterResources();
            return false;
        }
        return true;
    }

    ComPtr<IMFDXGIDeviceManager> m_dxgiMgr;
    ComPtr<IMFTransform> m_mft;
    ComPtr<IMFMediaEventGenerator> m_eventGen;
    ComPtr<ICodecAPI> m_codecApi;
    std::vector<uint8_t> m_seqHeader;
    NvencD3D11Encoder m_nvenc;
    bool m_usingDirectNvenc = false;
    bool m_usingDirectArgb = false;
    bool m_usingCrossAdapterNvenc = false;
    bool m_hasUploadedCrossFrame = false;
    bool m_hasCrossStaged = false;
    bool m_crossPendingUpload = false;
    int m_crossWriteIdx = 0;
    int m_lastCrossEncSlot = 0;
    ComPtr<ID3D11Device> m_encDevice;
    ComPtr<ID3D11DeviceContext> m_encCtx;
    ComPtr<ID3D11Texture2D> m_bgraRing[RING_SLOTS];
    ComPtr<ID3D11Texture2D> m_encNv12Ring[RING_SLOTS];
    ComPtr<ID3D11Texture2D> m_crossStagingNv12[CROSS_SLOTS];
    ComPtr<ID3D11Texture2D> m_encUploadNv12[CROSS_SLOTS];
    mutable std::mutex m_backendMtx;
    bool m_crossProdActive = false;
    std::atomic<bool> m_crossProdStop{ false };
    std::atomic<bool> m_crossProdFailed{ false };
    std::atomic<int> m_crossTargetFps{ 60 };
    std::atomic<int> m_latestReadyEncSlot{ -1 };
    std::atomic<int> m_encodingSlot{ -1 };
    std::atomic<uint64_t> m_crossFrameSeq{ 0 };
    uint64_t m_lastEncodedCrossSeq = 0;
    std::atomic<uint32_t> m_lastCrossCapUs{ 0 };
    std::atomic<bool> m_crossResUpdatePending{ false };
    std::atomic<int> m_crossResNewSrcW{ 0 };
    std::atomic<int> m_crossResNewSrcH{ 0 };
    std::mutex m_crossFirstMtx;
    std::condition_variable m_crossFirstCv;
    std::thread m_crossProdThread;
    bool m_errLogged = false;
};

int RunCliBench(const StreamConfig& cfg, double durationSec) {
    GpuMediaPipeline pipe;
    std::string err;
    if (!pipe.Init(cfg, err)) {
        std::cout << "{\"ok\":false,\"error\":\"" << JsonEscape(err) << "\"}\n";
        return 1;
    }

    const int targetFps = std::max(1, cfg.fps);
    const double frameInterval = 1.0 / static_cast<double>(targetFps);

    std::vector<double> capMsList;
    std::vector<double> encMsList;
    std::vector<double> frameMsList;
    capMsList.reserve(static_cast<size_t>(targetFps * durationSec + 64));
    encMsList.reserve(static_cast<size_t>(targetFps * durationSec + 64));
    frameMsList.reserve(static_cast<size_t>(targetFps * durationSec + 64));

    uint64_t totalBytes = 0;
    uint64_t frames = 0;

    unsigned int hwThreads = std::max(1u, std::thread::hardware_concurrency());

    // Warmup 24 frames so GPU exits P8/D3 idle clocks and ring/driver buffers settle before measurement
    for (int w = 0; w < 24; ++w) {
        EncodedAccessUnit warmUnit{};
        bool skipped = false;
        pipe.AcquireAndEncodeFrame(static_cast<uint64_t>(w) * 6944ULL, w == 0, true, false, warmUnit, skipped);
    }

    double wsStart = GetWorkingSetMb();
    double cpuStart = GetProcessCpuSec();
    auto wallStart = std::chrono::steady_clock::now();
    auto prevTick = wallStart;
    double nextDueSec = 0.0;

    while (true) {
        auto now = std::chrono::steady_clock::now();
        double elapsedSec = std::chrono::duration<double>(now - wallStart).count();
        if (elapsedSec >= durationSec) break;
        if (elapsedSec < nextDueSec) {
            double remMs = (nextDueSec - elapsedSec) * 1000.0;
            PaceSleepOrYield(remMs, targetFps);
            continue;
        }

        uint64_t ptsUs = static_cast<uint64_t>(elapsedSec * 1000000.0);
        EncodedAccessUnit unit{};
        bool skipped = false;
        bool ok = pipe.AcquireAndEncodeFrame(ptsUs, frames == 0, true, false, unit, skipped);
        if (!ok) continue;

        totalBytes += unit.data.size();
        capMsList.push_back(static_cast<double>(unit.capture_us) / 1000.0);
        encMsList.push_back(static_cast<double>(unit.encode_us) / 1000.0);
        ++frames;

        auto tickNow = std::chrono::steady_clock::now();
        double dtMs = std::chrono::duration<double, std::milli>(tickNow - prevTick).count();
        frameMsList.push_back(dtMs);
        prevTick = tickNow;

        double nowElapsed = std::chrono::duration<double>(tickNow - wallStart).count();
        nextDueSec += frameInterval;
        if (nextDueSec < nowElapsed - frameInterval) {
            nextDueSec = nowElapsed;
        }
    }

    double elapsed = std::max(0.001, std::chrono::duration<double>(std::chrono::steady_clock::now() - wallStart).count());
    double cpuUsed = std::max(0.0, GetProcessCpuSec() - cpuStart);
    double wsEnd = GetWorkingSetMb();

    double avgFps = static_cast<double>(frames) / elapsed;
    double avgCapMs = 0.0, avgEncMs = 0.0, p99Ms = 0.0;
    for (double v : capMsList) avgCapMs += v;
    for (double v : encMsList) avgEncMs += v;
    if (!capMsList.empty()) avgCapMs /= static_cast<double>(capMsList.size());
    if (!encMsList.empty()) avgEncMs /= static_cast<double>(encMsList.size());
    if (!frameMsList.empty()) {
        std::sort(frameMsList.begin(), frameMsList.end());
        size_t idx = std::min(frameMsList.size() - 1, static_cast<size_t>(std::floor(0.99 * static_cast<double>(frameMsList.size()))));
        p99Ms = frameMsList[idx];
    }
    double effMbps = (static_cast<double>(totalBytes) * 8.0) / elapsed / 1000000.0;
    double cpuPct = (cpuUsed / elapsed) * 100.0 / static_cast<double>(hwThreads);

    std::ostringstream ss;
    ss << "{\"ok\":true"
       << ",\"encoder\":\"" << JsonEscape(pipe.EncoderName()) << "\""
       << ",\"adapter\":\"" << JsonEscape(pipe.AdapterName()) << "\""
       << ",\"backend\":\"" << JsonEscape(pipe.CaptureBackend()) << "\""
       << ",\"codec\":\"" << JsonEscape(pipe.ActiveCodec()) << "\""
       << ",\"hardware\":" << (pipe.IsHardware() ? "true" : "false")
       << ",\"resolution\":\"" << pipe.OutWidth() << "x" << pipe.OutHeight() << "\""
       << ",\"target_fps\":" << targetFps
       << ",\"frames\":" << frames
       << ",\"elapsed_s\":" << elapsed
       << ",\"avg_fps\":" << avgFps
       << ",\"p99_frame_ms\":" << p99Ms
       << ",\"capture_ms\":" << avgCapMs
       << ",\"encode_ms\":" << avgEncMs
       << ",\"effective_mbps\":" << effMbps
       << ",\"cpu_pct\":" << cpuPct
       << ",\"working_set_start_mb\":" << wsStart
       << ",\"working_set_end_mb\":" << wsEnd
       << "}";
    std::cout << ss.str() << "\n";
    return 0;
}

int RunAdaptiveWorkBench() {
    StreamConfig cfg;
    cfg.width = 1920;
    cfg.height = 1080;
    cfg.fps = 60;
    cfg.bitrate_mbps = 15;
    cfg.codec = "h264";
    cfg.mode = "work";
    cfg.source = "gpu_surface";

    GpuMediaPipeline pipe;
    std::string err;
    if (!pipe.Init(cfg, err)) {
        std::cout << "{\"ok\":false,\"error\":\"" << JsonEscape(err) << "\"}\n";
        return 1;
    }

    // Warmup
    EncodedAccessUnit unit{};
    bool skipped = false;
    pipe.AcquireAndEncodeFrame(0, true, true, false, unit, skipped);

    // Phase A: 1.5s static surface -> keepalive every 250ms (~4 FPS <= 10 FPS)
    uint64_t staticEncoded = 0;
    auto t0 = std::chrono::steady_clock::now();
    auto lastKeepalive = t0;
    while (std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count() < 1.5) {
        auto now = std::chrono::steady_clock::now();
        bool needKeepalive = std::chrono::duration<double>(now - lastKeepalive).count() >= 0.25;
        uint64_t ptsUs = static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::microseconds>(now - t0).count());
        EncodedAccessUnit u{};
        bool sk = false;
        if (pipe.AcquireAndEncodeFrame(ptsUs, false, false, !needKeepalive, u, sk)) {
            if (!sk) {
                ++staticEncoded;
                lastKeepalive = now;
            }
        }
        Sleep(16);
    }
    double idleFps = static_cast<double>(staticEncoded) / 1.5;

    // Phase B: Sudden activity -> measure wake latency + 0.7s burst FPS
    auto triggerT = std::chrono::steady_clock::now();
    bool firstSeen = false;
    double burstLatencyMs = 999.0;
    uint64_t burstEncoded = 0;
    for (int i = 0; i < 42; ++i) {
        auto now = std::chrono::steady_clock::now();
        uint64_t ptsUs = static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::microseconds>(now - t0).count());
        EncodedAccessUnit u{};
        bool sk = false;
        if (pipe.AcquireAndEncodeFrame(ptsUs, false, true, true, u, sk) && !sk) {
            if (!firstSeen) {
                firstSeen = true;
                burstLatencyMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - triggerT).count();
            }
            ++burstEncoded;
        }
        Sleep(16);
    }
    double burstFps = static_cast<double>(burstEncoded) / (42.0 * 0.016);
    bool passed = (idleFps <= 10.0) && (burstLatencyMs < 100.0) && (burstFps >= 45.0);
    std::cout << "{\"ok\":true,\"idle_encoded_fps\":" << idleFps
              << ",\"burst_latency_ms\":" << burstLatencyMs
              << ",\"burst_fps\":" << burstFps
              << ",\"passed\":" << (passed ? "true" : "false") << "}\n";
    return passed ? 0 : 1;
}

class TcpStreamServer {
public:
    bool Start(uint16_t& outPort) {
        m_listenSock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (m_listenSock == INVALID_SOCKET) return false;
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        addr.sin_port = 0;
        if (bind(m_listenSock, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) return false;
        int len = sizeof(addr);
        if (getsockname(m_listenSock, reinterpret_cast<sockaddr*>(&addr), &len) != 0) return false;
        if (listen(m_listenSock, 4) != 0) return false;
        outPort = ntohs(addr.sin_port);
        m_running = true;
        m_acceptThread = std::thread([this]() { AcceptLoop(); });
        return true;
    }

    void Broadcast(const EncodedAccessUnit& unit) {
        FramePacketHeader hdr{};
        std::memcpy(hdr.magic, "ODAU", 4);
        hdr.codec = unit.codec_id;
        hdr.flags = static_cast<uint8_t>((unit.is_keyframe ? 1 : 0) | (unit.adaptive_idle ? 2 : 0));
        hdr.width = unit.width;
        hdr.height = unit.height;
        hdr.reserved = 0;
        hdr.pts_us = unit.pts_us;
        hdr.capture_us = unit.capture_us;
        hdr.encode_us = unit.encode_us;
        hdr.payload_len = static_cast<uint32_t>(unit.data.size());

        std::lock_guard<std::mutex> lk(m_cliMtx);
        for (auto it = m_clients.begin(); it != m_clients.end();) {
            SOCKET s = *it;
            if (!SendHeaderAndPayload(s, reinterpret_cast<const char*>(&hdr), static_cast<DWORD>(sizeof(hdr)),
                    unit.data.empty() ? nullptr : reinterpret_cast<const char*>(unit.data.data()),
                    static_cast<DWORD>(unit.data.size()))) {
                closesocket(s);
                it = m_clients.erase(it);
            } else {
                ++it;
            }
        }
    }

    void Stop() {
        m_running = false;
        if (m_listenSock != INVALID_SOCKET) {
            closesocket(m_listenSock);
            m_listenSock = INVALID_SOCKET;
        }
        if (m_acceptThread.joinable()) m_acceptThread.join();
        std::lock_guard<std::mutex> lk(m_cliMtx);
        for (SOCKET s : m_clients) closesocket(s);
        m_clients.clear();
    }

private:
    static bool SendHeaderAndPayload(SOCKET s, const char* hdr, DWORD hdrLen, const char* pay, DWORD payLen) {
        DWORD totalLen = hdrLen + payLen;
        DWORD totalSent = 0;
        while (totalSent < totalLen) {
            WSABUF bufs[2]{};
            DWORD bufCount = 0;
            if (totalSent < hdrLen) {
                bufs[bufCount].buf = const_cast<CHAR*>(hdr + totalSent);
                bufs[bufCount].len = hdrLen - totalSent;
                ++bufCount;
                if (pay && payLen > 0) {
                    bufs[bufCount].buf = const_cast<CHAR*>(pay);
                    bufs[bufCount].len = payLen;
                    ++bufCount;
                }
            } else if (pay) {
                DWORD payOff = totalSent - hdrLen;
                bufs[bufCount].buf = const_cast<CHAR*>(pay + payOff);
                bufs[bufCount].len = payLen - payOff;
                ++bufCount;
            }
            DWORD bytesSent = 0;
            if (WSASend(s, bufs, bufCount, &bytesSent, 0, nullptr, nullptr) == SOCKET_ERROR || bytesSent == 0) {
                return false;
            }
            totalSent += bytesSent;
        }
        return true;
    }

    void AcceptLoop() {
        while (m_running) {
            SOCKET cli = accept(m_listenSock, nullptr, nullptr);
            if (cli == INVALID_SOCKET) break;
            BOOL nodelay = TRUE;
            setsockopt(cli, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&nodelay), sizeof(nodelay));
            int sndBuf = 1048576;
            setsockopt(cli, SOL_SOCKET, SO_SNDBUF, reinterpret_cast<const char*>(&sndBuf), sizeof(sndBuf));
            std::lock_guard<std::mutex> lk(m_cliMtx);
            m_clients.push_back(cli);
        }
    }

    SOCKET m_listenSock = INVALID_SOCKET;
    std::atomic<bool> m_running{ false };
    std::thread m_acceptThread;
    std::mutex m_cliMtx;
    std::vector<SOCKET> m_clients;
};

int RunDaemonRpc(DWORD parentPid) {
    TcpStreamServer tcp;
    uint16_t tcpPort = 0;
    if (!tcp.Start(tcpPort)) {
        std::cout << "{\"type\":\"fatal\",\"error\":\"Failed to start loopback TCP bitstream socket\"}" << std::endl;
        return 1;
    }

    std::atomic<bool> quit{ false };
    std::thread parentWatchdog;
    if (parentPid != 0) {
        HANDLE hParent = OpenProcess(SYNCHRONIZE, FALSE, parentPid);
        if (hParent) {
            parentWatchdog = std::thread([hParent, &quit]() {
                while (!quit.load()) {
                    DWORD wr = WaitForSingleObject(hParent, 200);
                    if (wr == WAIT_OBJECT_0) {
                        quit.store(true);
                        // Terminate cleanly if stdin WaitForSingleObject is blocked on parent pipe
                        CloseHandle(hParent);
                        ExitProcess(0);
                    }
                }
                CloseHandle(hParent);
            });
        }
    }

    std::mutex rpcMtx;
    StreamConfig activeCfg{};
    std::atomic<bool> streaming{ false };
    std::atomic<bool> forceIdrReq{ false };
    std::atomic<bool> reconfigPending{ false };
    std::atomic<int> pendingBitrateMbps{ 0 };
    std::atomic<int> pendingFps{ 0 };
    std::mutex cfgMtx;

    struct LiveStats {
        double fps = 0.0;
        int fps_target = 60;
        double capture_ms = 0.0;
        double encode_ms = 0.0;
        double effective_mbps = 0.0;
        bool adaptive_idle = false;
        std::string encoder;
        std::string adapter;
        std::string backend;
        std::string resolution;
        bool hardware = false;
    } stats{};
    std::mutex statsMtx;

    std::mutex initMtx;
    std::condition_variable initCv;
    bool initReady = false;
    bool initSuccess = false;
    std::string initError;

    std::thread streamThread;
    auto startStreamWorker = [&]() {
        if (streamThread.joinable()) {
            streaming.store(false);
            streamThread.join();
        }
        {
            std::lock_guard<std::mutex> lk(initMtx);
            initReady = false;
            initSuccess = false;
            initError.clear();
        }
        streaming.store(true);
        streamThread = std::thread([&]() {
            GpuMediaPipeline pipe;
            std::string lastInitErr;
            auto initWithCfg = [&](const StreamConfig& c) -> bool {
                std::string err;
                if (!pipe.Init(c, err)) {
                    lastInitErr = err;
                    std::lock_guard<std::mutex> lk(rpcMtx);
                    std::cout << "{\"type\":\"error\",\"error\":\"" << JsonEscape(err) << "\"}" << std::endl;
                    return false;
                }
                {
                    std::lock_guard<std::mutex> lk(statsMtx);
                    stats.fps_target = c.fps;
                    stats.encoder = pipe.EncoderName();
                    stats.adapter = pipe.AdapterName();
                    stats.backend = pipe.CaptureBackend();
                    stats.resolution = std::to_string(pipe.OutWidth()) + "x" + std::to_string(pipe.OutHeight());
                    stats.hardware = pipe.IsHardware();
                }
                return true;
            };

            StreamConfig localCfg;
            {
                std::lock_guard<std::mutex> lk(cfgMtx);
                localCfg = activeCfg;
            }
            bool okInit = initWithCfg(localCfg);
            {
                std::lock_guard<std::mutex> lk(initMtx);
                initSuccess = okInit;
                initError = lastInitErr;
                initReady = true;
            }
            initCv.notify_all();
            if (!okInit) {
                streaming.store(false);
                return;
            }

            auto startT = std::chrono::steady_clock::now();
            auto lastKeepalive = startT;
            auto winStart = startT;
            uint64_t winFrames = 0;
            uint64_t winBytes = 0;
            double winCapMs = 0.0;
            double winEncMs = 0.0;
            double nextDueSec = 0.0;
            bool sentFirstFrame = false;
            int consecutiveFailures = 0;

            while (streaming.load() && !quit.load()) {
                if (reconfigPending.exchange(false)) {
                    {
                        std::lock_guard<std::mutex> lk(cfgMtx);
                        localCfg = activeCfg;
                    }
                    if (!initWithCfg(localCfg)) {
                        streaming.store(false);
                        break;
                    }
                    sentFirstFrame = false;
                    consecutiveFailures = 0;
                    forceIdrReq.store(true);
                    winStart = std::chrono::steady_clock::now();
                    winFrames = 0;
                    winBytes = 0;
                    winCapMs = 0.0;
                    winEncMs = 0.0;
                    nextDueSec = std::chrono::duration<double>(winStart - startT).count();
                } else {
                    int newBr = pendingBitrateMbps.exchange(0);
                    if (newBr > 0) {
                        localCfg.bitrate_mbps = newBr;
                        pipe.UpdateBitrate(newBr);
                    }
                    int newFps = pendingFps.exchange(0);
                    if (newFps > 0) {
                        localCfg.fps = newFps;
                        if (!pipe.UpdateFrameRate(newFps)) {
                            if (!initWithCfg(localCfg)) {
                                streaming.store(false);
                                break;
                            }
                            sentFirstFrame = false;
                            consecutiveFailures = 0;
                        }
                        forceIdrReq.store(true);
                        nextDueSec = std::chrono::duration<double>(std::chrono::steady_clock::now() - startT).count();
                        {
                            std::lock_guard<std::mutex> lk(statsMtx);
                            stats.fps_target = localCfg.fps;
                        }
                    }
                    std::lock_guard<std::mutex> lk(cfgMtx);
                    localCfg.mode = activeCfg.mode;
                }

                int fps = std::max(1, std::min(240, localCfg.fps));
                double interval = 1.0 / static_cast<double>(fps);
                auto now = std::chrono::steady_clock::now();
                double elapsedSec = std::chrono::duration<double>(now - startT).count();
                if (elapsedSec < nextDueSec) {
                    double remMs = (nextDueSec - elapsedSec) * 1000.0;
                    PaceSleepOrYield(remMs, fps);
                    continue;
                }

                bool doForceIdr = forceIdrReq.exchange(false) || !sentFirstFrame;
                bool isWorkMode = (localCfg.mode == "work");
                bool needKeepalive = std::chrono::duration<double>(now - lastKeepalive).count() >= 0.25;
                bool skipIfStatic = isWorkMode && !needKeepalive && !doForceIdr;

                uint64_t ptsUs = static_cast<uint64_t>(elapsedSec * 1000000.0);
                EncodedAccessUnit unit{};
                bool skippedStatic = false;
                bool ok = pipe.AcquireAndEncodeFrame(ptsUs, doForceIdr, true, skipIfStatic, unit, skippedStatic);
                if (!ok) {
                    ++consecutiveFailures;
                    if (consecutiveFailures >= 10) {
                        if (localCfg.source == "dxgi") {
                            localCfg.source = "gdi";
                            if (initWithCfg(localCfg)) {
                                sentFirstFrame = false;
                                consecutiveFailures = 0;
                                continue;
                            }
                        }
                        {
                            std::lock_guard<std::mutex> lk(rpcMtx);
                            std::cout << "{\"type\":\"error\",\"error\":\"AcquireAndEncodeFrame failed 10 consecutive frames\"}" << std::endl;
                        }
                        streaming.store(false);
                        break;
                    }
                    Sleep(5);
                    continue;
                }
                consecutiveFailures = 0;

                if (!skippedStatic) {
                    unit.adaptive_idle = false;
                    tcp.Broadcast(unit);
                    sentFirstFrame = true;
                    lastKeepalive = std::chrono::steady_clock::now();
                    ++winFrames;
                    winBytes += unit.data.size();
                    winCapMs += static_cast<double>(unit.capture_us) / 1000.0;
                    winEncMs += static_cast<double>(unit.encode_us) / 1000.0;
                }

                auto tickNow = std::chrono::steady_clock::now();
                double winSec = std::chrono::duration<double>(tickNow - winStart).count();
                if (winSec >= 0.5) {
                    std::lock_guard<std::mutex> lk(statsMtx);
                    stats.fps = static_cast<double>(winFrames) / winSec;
                    stats.capture_ms = (winFrames > 0) ? (winCapMs / static_cast<double>(winFrames)) : 0.0;
                    stats.encode_ms = (winFrames > 0) ? (winEncMs / static_cast<double>(winFrames)) : 0.0;
                    stats.effective_mbps = (static_cast<double>(winBytes) * 8.0) / winSec / 1000000.0;
                    stats.adaptive_idle = skippedStatic;
                    stats.backend = pipe.CaptureBackend();
                    stats.resolution = std::to_string(pipe.OutWidth()) + "x" + std::to_string(pipe.OutHeight());
                    winStart = tickNow;
                    winFrames = 0;
                    winBytes = 0;
                    winCapMs = 0.0;
                    winEncMs = 0.0;
                }

                double nowElapsed = std::chrono::duration<double>(tickNow - startT).count();
                nextDueSec += interval;
                if (nextDueSec < nowElapsed - interval) nextDueSec = nowElapsed;
            }
            pipe.Shutdown();
        });
    };

    {
        std::lock_guard<std::mutex> lk(rpcMtx);
        std::cout << "{\"type\":\"ready\",\"port\":" << tcpPort << "}" << std::endl;
    }

    std::string line;
    while (!quit.load() && std::getline(std::cin, line)) {
        if (line.empty()) continue;
        std::string cmd = ToLowerAscii(JsonGetString(line, "cmd"));
        int id = JsonGetInt(line, "id", 0);

        if (cmd == "probe") {
            auto adapters = EnumerateAdapters();
            auto encoders = EnumerateEncoders();
            std::lock_guard<std::mutex> lk(rpcMtx);
            std::cout << "{\"id\":" << id << ",\"ok\":true,\"data\":" << BuildProbeJson(adapters, encoders) << "}" << std::endl;
        } else if (cmd == "configure" || cmd == "start") {
            bool cfgChangedReinit = false;
            int newBitrate = 0;
            int newFps = 0;
            {
                std::lock_guard<std::mutex> lk(cfgMtx);
                StreamConfig prevCfg = activeCfg;
                int w = JsonGetInt(line, "width", activeCfg.width);
                int h = JsonGetInt(line, "height", activeCfg.height);
                int fps = JsonGetInt(line, "fps", activeCfg.fps);
                int mbps = JsonGetInt(line, "bitrate_mbps", activeCfg.bitrate_mbps);
                std::string codec = JsonGetString(line, "codec", activeCfg.codec);
                std::string mode = JsonGetString(line, "mode", activeCfg.mode);
                std::string src = JsonGetString(line, "source", activeCfg.source);
                int monIdx = JsonGetInt(line, "monitor_idx", activeCfg.monitor_idx);
                activeCfg.width = std::max(0, w);
                activeCfg.height = std::max(0, h);
                activeCfg.fps = std::max(1, std::min(240, fps));
                activeCfg.bitrate_mbps = std::max(2, std::min(120, mbps));
                if (!codec.empty()) activeCfg.codec = ToLowerAscii(codec);
                if (!mode.empty()) activeCfg.mode = ToLowerAscii(mode);
                if (!src.empty()) activeCfg.source = ToLowerAscii(src);
                activeCfg.monitor_idx = std::max(0, monIdx);

                if (activeCfg.width != prevCfg.width || activeCfg.height != prevCfg.height ||
                    activeCfg.codec != prevCfg.codec || activeCfg.source != prevCfg.source ||
                    activeCfg.monitor_idx != prevCfg.monitor_idx) {
                    cfgChangedReinit = true;
                } else {
                    if (activeCfg.fps != prevCfg.fps) {
                        newFps = activeCfg.fps;
                    }
                    if (activeCfg.bitrate_mbps != prevCfg.bitrate_mbps) {
                        newBitrate = activeCfg.bitrate_mbps;
                    }
                }
            }
            if (cmd == "start") {
                bool okStart = true;
                std::string startErr;
                if (!streaming.load() || cfgChangedReinit) {
                    startStreamWorker();
                    std::unique_lock<std::mutex> ilk(initMtx);
                    initCv.wait(ilk, [&]() { return initReady || quit.load(); });
                    okStart = initSuccess && !quit.load();
                    startErr = initError;
                } else {
                    if (newBitrate > 0) pendingBitrateMbps.store(newBitrate);
                    if (newFps > 0) pendingFps.store(newFps);
                }

                LiveStats snap;
                {
                    std::lock_guard<std::mutex> lk(statsMtx);
                    snap = stats;
                }
                std::lock_guard<std::mutex> lk(rpcMtx);
                if (okStart) {
                    std::cout << "{\"id\":" << id << ",\"ok\":true,\"port\":" << tcpPort
                              << ",\"target_fps\":" << snap.fps_target
                              << ",\"encoder\":\"" << JsonEscape(snap.encoder) << "\""
                              << ",\"adapter\":\"" << JsonEscape(snap.adapter) << "\""
                              << ",\"backend\":\"" << JsonEscape(snap.backend) << "\""
                              << ",\"resolution\":\"" << JsonEscape(snap.resolution) << "\""
                              << ",\"hardware\":" << (snap.hardware ? "true" : "false")
                              << "}" << std::endl;
                } else {
                    std::cout << "{\"id\":" << id << ",\"ok\":false,\"error\":\""
                              << JsonEscape(startErr.empty() ? "Pipeline init failed" : startErr)
                              << "\"}" << std::endl;
                }
            } else {
                if (streaming.load()) {
                    if (cfgChangedReinit) {
                        reconfigPending.store(true);
                    } else {
                        if (newBitrate > 0) pendingBitrateMbps.store(newBitrate);
                        if (newFps > 0) pendingFps.store(newFps);
                    }
                }
                std::lock_guard<std::mutex> lk(rpcMtx);
                std::cout << "{\"id\":" << id << ",\"ok\":true,\"port\":" << tcpPort << "}" << std::endl;
            }
        } else if (cmd == "update_bitrate") {
            int mbps = std::max(2, std::min(120, JsonGetInt(line, "bitrate_mbps", 25)));
            {
                std::lock_guard<std::mutex> lk(cfgMtx);
                activeCfg.bitrate_mbps = mbps;
            }
            if (streaming.load()) {
                pendingBitrateMbps.store(mbps);
            }
            std::lock_guard<std::mutex> lk(rpcMtx);
            std::cout << "{\"id\":" << id << ",\"ok\":true,\"bitrate_mbps\":" << mbps << "}" << std::endl;
        } else if (cmd == "force_keyframe") {
            forceIdrReq.store(true);
            std::lock_guard<std::mutex> lk(rpcMtx);
            std::cout << "{\"id\":" << id << ",\"ok\":true}" << std::endl;
        } else if (cmd == "get_stats") {
            LiveStats snap;
            {
                std::lock_guard<std::mutex> lk(statsMtx);
                snap = stats;
            }
            std::lock_guard<std::mutex> lk(rpcMtx);
            std::cout << "{\"id\":" << id << ",\"ok\":true"
                      << ",\"running\":" << (streaming.load() ? "true" : "false")
                      << ",\"fps\":" << snap.fps
                      << ",\"target_fps\":" << snap.fps_target
                      << ",\"capture_ms\":" << snap.capture_ms
                      << ",\"encode_ms\":" << snap.encode_ms
                      << ",\"effective_mbps\":" << snap.effective_mbps
                      << ",\"adaptive_idle\":" << (snap.adaptive_idle ? "true" : "false")
                      << ",\"encoder\":\"" << JsonEscape(snap.encoder) << "\""
                      << ",\"adapter\":\"" << JsonEscape(snap.adapter) << "\""
                      << ",\"backend\":\"" << JsonEscape(snap.backend) << "\""
                      << ",\"resolution\":\"" << JsonEscape(snap.resolution) << "\""
                      << ",\"hardware\":" << (snap.hardware ? "true" : "false")
                      << ",\"working_set_mb\":" << GetWorkingSetMb()
                      << "}" << std::endl;
        } else if (cmd == "stop") {
            streaming.store(false);
            if (streamThread.joinable()) streamThread.join();
            std::lock_guard<std::mutex> lk(rpcMtx);
            std::cout << "{\"id\":" << id << ",\"ok\":true}" << std::endl;
        } else if (cmd == "shutdown") {
            quit.store(true);
            std::lock_guard<std::mutex> lk(rpcMtx);
            std::cout << "{\"id\":" << id << ",\"ok\":true}" << std::endl;
            break;
        } else {
            std::lock_guard<std::mutex> lk(rpcMtx);
            std::cout << "{\"id\":" << id << ",\"ok\":false,\"error\":\"unknown command\"}" << std::endl;
        }
    }

    quit.store(true);
    streaming.store(false);
    if (streamThread.joinable()) streamThread.join();
    tcp.Stop();
    if (parentWatchdog.joinable()) parentWatchdog.join();
    return 0;
}

} // namespace

int main(int argc, char** argv) {
    ComInitGuard comGuard;

    bool doProbe = false;
    bool doBench = false;
    bool doBenchWork = false;
    DWORD parentPid = 0;
    double benchDur = 3.0;
    StreamConfig cfg{};

    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        auto nextVal = [&](const char* def = "") -> std::string {
            if (i + 1 < argc) return argv[++i];
            return def;
        };
        if (arg == "--probe") doProbe = true;
        else if (arg == "--bench") doBench = true;
        else if (arg == "--bench-work") doBenchWork = true;
        else if (arg == "--parent-pid") parentPid = static_cast<DWORD>(std::strtoul(nextVal("0").c_str(), nullptr, 10));
        else if (arg == "--codec") cfg.codec = nextVal("h264");
        else if (arg == "--width") cfg.width = std::atoi(nextVal("1920").c_str());
        else if (arg == "--height") cfg.height = std::atoi(nextVal("1080").c_str());
        else if (arg == "--fps") cfg.fps = std::atoi(nextVal("60").c_str());
        else if (arg == "--bitrate") cfg.bitrate_mbps = std::atoi(nextVal("25").c_str());
        else if (arg == "--duration") benchDur = std::atof(nextVal("3.0").c_str());
        else if (arg == "--source") cfg.source = nextVal("gpu_surface");
        else if (arg == "--monitor") cfg.monitor_idx = std::atoi(nextVal("0").c_str());
    }

    if (doProbe) {
        auto adapters = EnumerateAdapters();
        auto encoders = EnumerateEncoders();
        std::cout << BuildProbeJson(adapters, encoders) << "\n";
        return 0;
    }
    if (doBenchWork) {
        return RunAdaptiveWorkBench();
    }
    if (doBench) {
        return RunCliBench(cfg, benchDur);
    }
    return RunDaemonRpc(parentPid);
}
