#include <algorithm>
#include <cmath>
#include <cstdint>
#include <vector>

// Apply a soft edge mask to the premultiplied BGRA frame from the renderer.
extern "C" __declspec(dllexport) void __stdcall AuraApplyRetraction(
    void* pixels, unsigned width, unsigned height, float amount, float inset) {
    if (!pixels || !width || !height || amount <= 0.0f) return;
    auto* data = static_cast<std::uint32_t*>(pixels);
    amount = std::clamp(amount, 0.0f, 1.0f);
    if (amount >= 0.9999f) {
        std::fill_n(data, static_cast<size_t>(width) * height, 0u);
        return;
    }
    const float reach = std::clamp(std::min(width, height) * 0.24f, 64.0f, 512.0f);
    const float limit = std::max(1.0f, reach * (1.0f - amount));
    const float feather = std::max(1.0f, limit * 0.65f);
    float blend = std::clamp(amount / 0.2f, 0.0f, 1.0f);
    blend = blend * blend * (3.0f - 2.0f * blend);
    float fade = std::clamp((amount - 0.85f) / 0.15f, 0.0f, 1.0f);
    fade = 1.0f - fade * fade * (3.0f - 2.0f * fade);
    const unsigned maxDist = std::min(std::min(width, height) / 2, static_cast<unsigned>(std::ceil(std::max(0.0f, inset) + reach)) + 2);
    std::vector<unsigned> mask(maxDist + 1);
    for (unsigned i = 0; i <= maxDist; ++i) {
        float d = std::max(0.0f, static_cast<float>(i) - inset);
        float t = std::clamp((d - (limit - feather)) / feather, 0.0f, 1.0f);
        float a = (1.0f - blend * t * t * (3.0f - 2.0f * t)) * fade;
        mask[i] = static_cast<unsigned>(std::clamp(a * 255.0f, 0.0f, 255.0f));
    }
    for (unsigned y = 0; y < height; ++y) {
        unsigned dy = std::min(y, height - 1 - y);
        for (unsigned x = 0; x < width; ++x) {
            auto& pixel = data[static_cast<size_t>(y) * width + x];
            if (!(pixel >> 24)) continue;
            unsigned d = std::min(dy, std::min(x, width - 1 - x));
            unsigned a = mask[std::min(d, maxDist)];
            if (a == 255) continue;
            unsigned b = ((pixel & 255u) * a + 127u) / 255u;
            unsigned g = (((pixel >> 8) & 255u) * a + 127u) / 255u;
            unsigned r = (((pixel >> 16) & 255u) * a + 127u) / 255u;
            unsigned alpha = ((pixel >> 24) * a + 127u) / 255u;
            pixel = b | (g << 8) | (r << 16) | (alpha << 24);
        }
    }
}
