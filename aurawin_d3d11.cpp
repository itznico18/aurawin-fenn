#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <d3dcompiler.h>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <cwchar>

#pragma comment(lib, "d3d11.lib")
#pragma comment(lib, "dxgi.lib")
#pragma comment(lib, "d3dcompiler.lib")

struct alignas(16) Params {
    float dimensions[4]; // width, height, inset, corner radius
    float shape[4];      // thickness, glow, haze, bump amount
    float motion[4];     // reactivity, flow, one-stretch enabled, stretch length
    float timing[4];     // time, flow speed, roundness, beat punch
    float controls[4];   // bass, idle glow, reserved, reserved
    float colors[16];    // four RGBA palette stops
    float spectrum[64];  // 64 audio bands
    float peaks[128];    // up to 32 peak locations and levels
    float peakMeta[4];   // peak count
};

struct Renderer {
    ID3D11Device* device = nullptr;
    ID3D11DeviceContext* context = nullptr;
    ID3D11ComputeShader* shader = nullptr;
    ID3D11Buffer* constants = nullptr;
    ID3D11Texture2D* output = nullptr;
    ID3D11Texture2D* staging = nullptr;
    ID3D11UnorderedAccessView* outputUav = nullptr;
    UINT width = 0, height = 0;
    wchar_t adapterName[128] = L"Direct3D hardware adapter";
    ~Renderer() {
        if (outputUav) outputUav->Release();
        if (staging) staging->Release();
        if (output) output->Release();
        if (constants) constants->Release();
        if (shader) shader->Release();
        if (context) context->Release();
        if (device) device->Release();
    }
};

static const char* shaderSource = R"HLSL(
cbuffer C : register(b0) {
    float4 dimensions;
    float4 shape;
    float4 motion;
    float4 timing;
    float4 controls;
    float4 colors[4];
    float4 spectrum[16];
    float4 peaks[32];
    float4 peakMeta;
};
RWTexture2D<float4> outputImage : register(u0);
float band(uint i) { float4 v=spectrum[i>>2]; return v[i&3]; }
float audioAt(float f) {
    float p=saturate(f)*63.0; uint i=(uint)p, j=min(i+1,63); float u=p-i;
    float a=band(i==0?0:i-1), b=band(i), c=band(j), d=band(min(j+1,63));
    float v=0.5*((2*b)+(-a+c)*u+(2*a-5*b+4*c-d)*u*u+(-a+3*b-3*c+d)*u*u*u);
    return saturate(v);
}
float4 paletteAt(float t) {
    float p=frac(t-motion.y)*4.0; uint i=(uint)p; float u=smoothstep(0.0,1.0,frac(p));
    return lerp(colors[i],colors[(i+1)&3],u);
}
float wrappedDistance(float t, float c) {
    float d=abs(t-c); return min(d,1.0-d);
}
float bumpLobe(float t, float c, float sigma) {
    float x=saturate(1.0-wrappedDistance(t,c)/max(0.0001,sigma));
    return x*x*(3.0-2.0*x);
}
float roundedRectSdf(float2 p, float2 halfSize, float r) {
    float2 q=abs(p)-halfSize+r;
    return length(max(q,0.0))+min(max(q.x,q.y),0.0)-r;
}
float perimeterAt(float2 b, float w, float h, float r) {
    float top=max(0.0,w-2.0*r), side=max(0.0,h-2.0*r), q=1.57079632679*r;
    float per=2.0*top+2.0*side+4.0*q;
    if (per<1.0) return 0.0;
    float d;
    if (r<0.5) {
        if (b.y<0.5) d=clamp(b.x,0.0,w);
        else if (b.x>w-0.5) d=w+clamp(b.y,0.0,h);
        else if (b.y>h-0.5) d=w+h+clamp(w-b.x,0.0,w);
        else d=2.0*w+h+clamp(h-b.y,0.0,h);
        return frac(d/per);
    }
    if (b.y<r && b.x<=w-r) d=clamp(b.x-r,0.0,top);
    else if (b.x>w-r && b.y<r) {
        float a=atan2(b.y-r,b.x-(w-r)); d=top+(a+1.57079632679)*r;
    } else if (b.x>w-r && b.y<=h-r) d=top+q+clamp(b.y-r,0.0,side);
    else if (b.x>w-r && b.y>h-r) {
        float a=atan2(b.y-(h-r),b.x-(w-r)); d=top+q+side+a*r;
    } else if (b.y>h-r && b.x>=r) d=top+q+side+q+clamp(w-r-b.x,0.0,top);
    else if (b.x<r && b.y>h-r) {
        float a=atan2(b.y-(h-r),b.x-r); d=2.0*top+2.0*q+side+(a-1.57079632679)*r;
    } else if (b.x<r && b.y>=r) d=2.0*top+side+3.0*q+clamp(h-r-b.y,0.0,side);
    else {
        float a=atan2(b.y-r,b.x-r); if (a<0.0) a+=6.28318530718;
        d=2.0*top+2.0*side+3.0*q+(a-3.14159265359)*r;
    }
    return frac(d/per);
}
[numthreads(16,16,1)]
void main(uint3 id:SV_DispatchThreadID) {
    uint w=(uint)dimensions.x,h=(uint)dimensions.y;
    if(id.x>=w||id.y>=h) return;
    float inset=max(0.0,dimensions.z), radius=clamp(dimensions.w,0.0,min(w,h)*0.5-inset);
    float sw=max(1.0,w-2.0*inset), sh=max(1.0,h-2.0*inset);
    float2 local=float2(id.xy)+0.5-float2(inset,inset);
    float2 center=float2(sw,sh)*0.5;
    float2 centered=local-center;
    float sdf=roundedRectSdf(centered,float2(sw,sh)*0.5,radius);
    float2 q=abs(centered)-(float2(sw,sh)*0.5-radius);
    float2 outside=max(q,0.0);
    float2 normal;
    if(any(outside>0.0)) normal=sign(centered)*normalize(outside);
    else normal=(q.x>q.y)?float2(sign(centered.x),0.0):float2(0.0,sign(centered.y));
    float2 boundary=local-normal*sdf;
    float t=perimeterAt(boundary,sw,sh,radius);
    float perimeter=2.0*(sw+sh-4.0*radius)+6.28318530718*radius;
    float top=max(0.0,sw-2.0*radius), side=max(0.0,sh-2.0*radius), quarter=1.57079632679*radius;
    float c0=(top+0.5*quarter)/max(1.0,perimeter);
    float c1=(top+quarter+side+0.5*quarter)/max(1.0,perimeter);
    float c2=(2.0*top+2.0*quarter+side+0.5*quarter)/max(1.0,perimeter);
    float c3=(2.0*top+2.0*side+3.5*quarter)/max(1.0,perimeter);
    float cornerDistance=min(min(wrappedDistance(t,c0),wrappedDistance(t,c1)),
                             min(wrappedDistance(t,c2),wrappedDistance(t,c3)))*perimeter;
    float cornerFactor=smoothstep(0.0,max(40.0,radius+40.0),cornerDistance);
    float cornerGlow=1.0-cornerFactor;
    float bassCenter=(top+quarter+side+quarter+top*0.5)/max(1.0,perimeter);
    float d=abs(frac(t-bassCenter+1.5)-0.5)*2.0;
    float bassEnergy=0.0;
    [unroll] for(uint bi=0;bi<12;bi++) bassEnergy+=band(bi);
    bassEnergy/=12.0;
    float bassNear=1.0-smoothstep(0.015,0.11,d);
    // Keep the low-to-high perimeter map, while giving the top the same
    // upper-mid contribution that already animates the side edges.
    float localNote=max(audioAt(d),audioAt(min(d,0.30))*1.30);
    float energy=max(localNote,bassEnergy*bassNear*(0.45+controls.x*0.65));
    energy=saturate(energy);
    float reactive=clamp(motion.x,0.0,1.43);
    // Keep the outer screen edge anchored. At silence the colored rim is thin,
    // slightly fuller along straight middles and slimmer through the corners.
    // Each audio peak pushes the inner edge inward as a broad liquid bulge.
    float inward=max(0.0,-sdf);
    float profile=lerp(0.42,1.0,cornerFactor);
    float idleDepth=lerp(6.0,10.0,profile);
    // The thickness slider is the hard ceiling. Peaks drive the colored fill
    // all the way to that ceiling, but no separate bump term can exceed it.
    float thicknessLimit=shape.x*(1.0+0.15*smoothstep(1.5,16.0,shape.x));
    float maxDepth=idleDepth+thicknessLimit*profile;
    // Keep the colored line thin and add localized, rounded protrusions.
    // Their spectrum positions stay anchored; audio notes control their height.
    float vocalActivity=saturate(controls.w*3.8);
    float noteActivity=max(energy,max(controls.z*0.85,vocalActivity*0.60));
    float bumpStrength=saturate(pow(noteActivity,0.62)*(0.65+0.65*reactive)
        *(0.55+0.75*max(0.0,shape.w))+0.10*max(0.0,timing.w)
        +0.18*vocalActivity);
    float bassBurst=smoothstep(0.08,0.45,bassEnergy)*pow(bassEnergy,0.5)
        *(0.60+0.40*max(0.0,controls.x));
    bumpStrength=saturate(bumpStrength+bassBurst*bassNear*0.55);
    float sigma=(0.012+max(0.0,shape.w)*0.006)
        *(0.85+0.15*clamp(timing.z,0.0,1.43));
    float lobes=0.0;
    uint peakCount=min((uint)peakMeta.x,32u);
    [loop] for(uint pi=0;pi<peakCount;pi++) {
        float frequency=peaks[pi].x;
        float peakAmount=smoothstep(0.035,0.28,peaks[pi].y);
        float centerA=frac(bassCenter+frequency*0.5);
        float centerB=frac(bassCenter-frequency*0.5);
        float peakShape=max(bumpLobe(t,centerA,sigma),bumpLobe(t,centerB,sigma))*peakAmount;
        lobes=max(lobes,peakShape);
    }
    float surge=max(energy,bassBurst*bassNear);
    float protrusion=(maxDepth-idleDepth)*(1.0+2.5*surge)*bumpStrength*lobes;
    float retract=saturate(peakMeta.z);
    float fillDepth=lerp(idleDepth+min(protrusion,min(sw,sh)*0.035),0.5,retract);
    float feather=2.0+max(0.0,shape.z)*1.2;
    float fill=1.0-smoothstep(fillDepth-feather,fillDepth+feather,inward);
    if(sdf>0.0) fill=0.0;
    float mistWidth=max(0.5,(shape.y*20.0+shape.z*55.0+cornerGlow*28.0)*(1.0-retract));
    float mistStrength=max(0.0,shape.z)*(0.26+0.14*max(0.0,shape.y))
        +cornerGlow*(max(0.0,shape.y)*0.12+max(0.0,shape.z)*0.16);
    float mistDistance=max(0.0,inward-fillDepth);
    float insideMist=(exp(-mistDistance/mistWidth)*0.72
        +exp(-mistDistance/(mistWidth*2.2))*0.28)*mistStrength;
    // Keep haze inside the monitor: it softly finishes the colored band
    // toward the screen interior and never spills outward past the edge.
    float glowMist=insideMist*(1.0-retract);
    float alpha=min(0.96,fill*(0.50+0.12*max(0.0,controls.y)+0.10*energy)+glowMist);
    alpha*=1.0-smoothstep(0.90,1.0,retract);
    if(motion.z>0.5) {
        float head=frac(timing.x*(0.15+timing.y*0.85));
        if(frac(head-t+1.0)>motion.w) alpha=0.0;
    }
    float4 c=paletteAt(t);
    float depthShade=saturate(inward/max(fillDepth,1.0));
    float3 rgb=min(1.0,c.rgb*(1.04-0.17*depthShade)+0.025);
    rgb=lerp(rgb,1.0,saturate(glowMist*0.75));
    float bassHit=saturate((bassEnergy-0.10)*1.8);
    float onsetWhiten=saturate(timing.w)*0.58;
    float whiteLift=max(bassHit,onsetWhiten)*0.78;
    rgb=lerp(rgb,1.0,whiteLift);
    outputImage[id.xy]=float4(rgb*alpha,alpha);
}
)HLSL";

static HRESULT createSurface(Renderer* r, UINT w, UINT h) {
    if (r->outputUav) { r->outputUav->Release(); r->outputUav=nullptr; }
    if (r->output) { r->output->Release(); r->output=nullptr; }
    if (r->staging) { r->staging->Release(); r->staging=nullptr; }
    D3D11_TEXTURE2D_DESC d{}; d.Width=w; d.Height=h; d.MipLevels=1; d.ArraySize=1;
    d.Format=DXGI_FORMAT_R8G8B8A8_UNORM; d.SampleDesc.Count=1;
    d.Usage=D3D11_USAGE_DEFAULT; d.BindFlags=D3D11_BIND_UNORDERED_ACCESS;
    HRESULT hr=r->device->CreateTexture2D(&d,nullptr,&r->output); if(FAILED(hr)) return hr;
    D3D11_UNORDERED_ACCESS_VIEW_DESC u{}; u.Format=d.Format; u.ViewDimension=D3D11_UAV_DIMENSION_TEXTURE2D;
    hr=r->device->CreateUnorderedAccessView(r->output,&u,&r->outputUav); if(FAILED(hr)) return hr;
    d.Usage=D3D11_USAGE_STAGING; d.BindFlags=0; d.CPUAccessFlags=D3D11_CPU_ACCESS_READ;
    hr=r->device->CreateTexture2D(&d,nullptr,&r->staging); if(FAILED(hr)) return hr;
    r->width=w; r->height=h; return S_OK;
}

extern "C" __declspec(dllexport) int __stdcall AuraD3D11Create(void** out, UINT w, UINT h) {
    if(!out||!w||!h) return E_INVALIDARG;
    *out=nullptr;
    Renderer* r=new(std::nothrow) Renderer(); if(!r) return E_OUTOFMEMORY;
    IDXGIFactory1* factory=nullptr; IDXGIAdapter1* chosen=nullptr;
    HRESULT hr=CreateDXGIFactory1(__uuidof(IDXGIFactory1),(void**)&factory);
    if(SUCCEEDED(hr)) {
        for(UINT i=0;;++i) {
            IDXGIAdapter1* a=nullptr; if(factory->EnumAdapters1(i,&a)==DXGI_ERROR_NOT_FOUND) break;
            DXGI_ADAPTER_DESC1 desc{}; a->GetDesc1(&desc);
            if(!(desc.Flags&DXGI_ADAPTER_FLAG_SOFTWARE) && (desc.VendorId==0x1002 || desc.VendorId==0x10DE)) {
                chosen=a; break;
            }
            a->Release();
        }
    }
    D3D_FEATURE_LEVEL level{};
    if(chosen) {
        DXGI_ADAPTER_DESC1 desc{}; chosen->GetDesc1(&desc);
        wcsncpy_s(r->adapterName,desc.Description,_TRUNCATE);
        hr=D3D11CreateDevice(chosen,D3D_DRIVER_TYPE_UNKNOWN,nullptr,D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            nullptr,0,D3D11_SDK_VERSION,&r->device,&level,&r->context);
    }
    else hr=E_FAIL;
    if(chosen) chosen->Release(); if(factory) factory->Release();
    if(FAILED(hr)) hr=D3D11CreateDevice(nullptr,D3D_DRIVER_TYPE_HARDWARE,nullptr,D3D11_CREATE_DEVICE_BGRA_SUPPORT,
        nullptr,0,D3D11_SDK_VERSION,&r->device,&level,&r->context);
    if(FAILED(hr)) { delete r; return hr; }
    ID3DBlob *code=nullptr,*errors=nullptr;
    hr=D3DCompile(shaderSource,strlen(shaderSource),"AuraWinD3D11",nullptr,nullptr,"main","cs_5_0",
        D3DCOMPILE_OPTIMIZATION_LEVEL3,0,&code,&errors);
    if(errors) errors->Release();
    if(SUCCEEDED(hr)) hr=r->device->CreateComputeShader(code->GetBufferPointer(),code->GetBufferSize(),nullptr,&r->shader);
    if(code) code->Release();
    if(SUCCEEDED(hr)) {
        D3D11_BUFFER_DESC b{}; b.ByteWidth=sizeof(Params); b.Usage=D3D11_USAGE_DEFAULT;
        b.BindFlags=D3D11_BIND_CONSTANT_BUFFER;
        hr=r->device->CreateBuffer(&b,nullptr,&r->constants);
    }
    if(SUCCEEDED(hr)) hr=createSurface(r,w,h);
    if(FAILED(hr)) { delete r; return hr; }
    *out=r; return S_OK;
}

extern "C" __declspec(dllexport) int __stdcall AuraD3D11Draw(void* handle, unsigned char* dib,
    UINT w, UINT h, float inset, float radius, float thickness, float glow, float haze,
    float bumps, float reactivity, float flow, float stretch, float length, float now, float speed,
    float roundness, float beatPunch, float bassControl, float idle, float retract,
    const float* colors, const float* spectrum) {
    Renderer* r=(Renderer*)handle; if(!r||!dib||!colors||!spectrum) return E_INVALIDARG;
    HRESULT hr=S_OK; if(r->width!=w||r->height!=h) hr=createSurface(r,w,h); if(FAILED(hr)) return hr;
    Params p{}; p.dimensions[0]=(float)w; p.dimensions[1]=(float)h; p.dimensions[2]=inset; p.dimensions[3]=radius;
    p.shape[0]=thickness; p.shape[1]=glow; p.shape[2]=haze; p.shape[3]=bumps;
    p.motion[0]=reactivity; p.motion[1]=flow; p.motion[2]=stretch; p.motion[3]=length;
    p.timing[0]=now; p.timing[1]=speed; p.timing[2]=roundness; p.timing[3]=beatPunch;
    p.controls[0]=bassControl; p.controls[1]=idle;
    float midHighPower=0.0f, vocalPower=0.0f;
    for(UINT i=12;i<64;++i) midHighPower+=spectrum[i]*spectrum[i];
    for(UINT i=12;i<44;++i) vocalPower+=spectrum[i]*spectrum[i];
    p.controls[2]=std::sqrt(midHighPower/52.0f);
    p.controls[3]=std::sqrt(vocalPower/32.0f);
    memcpy(p.colors,colors,sizeof(p.colors)); memcpy(p.spectrum,spectrum,sizeof(p.spectrum));
    UINT peakCount=0;
    float peakBands[32]{}, peakLevels[32]{};
    for(UINT i=1;i<63;++i) {
        float level=spectrum[i];
        if(level<0.025f || level<spectrum[i-1] || level<=spectrum[i+1]) continue;
        UINT slot=peakCount;
        if(peakCount<32) ++peakCount;
        else {
            slot=0;
            for(UINT j=1;j<32;++j) if(peakLevels[j]<peakLevels[slot]) slot=j;
            if(level<=peakLevels[slot]) continue;
        }
        peakBands[slot]=(float)i/63.0f;
        peakLevels[slot]=level;
    }
    for(UINT i=0;i<peakCount;++i) {
        p.peaks[i*4]=peakBands[i];
        p.peaks[i*4+1]=peakLevels[i];
    }
    p.peakMeta[0]=(float)peakCount;
    p.peakMeta[2]=std::clamp(retract,0.0f,1.0f);
    r->context->UpdateSubresource(r->constants,0,nullptr,&p,0,0);
    r->context->CSSetShader(r->shader,nullptr,0); r->context->CSSetConstantBuffers(0,1,&r->constants);
    r->context->CSSetUnorderedAccessViews(0,1,&r->outputUav,nullptr);
    r->context->Dispatch((w+15)/16,(h+15)/16,1);
    ID3D11UnorderedAccessView* nullUav=nullptr; r->context->CSSetUnorderedAccessViews(0,1,&nullUav,nullptr);
    r->context->CopyResource(r->staging,r->output);
    D3D11_MAPPED_SUBRESOURCE mapped{}; hr=r->context->Map(r->staging,0,D3D11_MAP_READ,0,&mapped);
    if(FAILED(hr)) return hr;
    for(UINT y=0;y<h;++y) {
        const unsigned char* src=(const unsigned char*)mapped.pData+(size_t)y*mapped.RowPitch;
        unsigned char* dst=dib+(size_t)y*w*4;
        for(UINT x=0;x<w;++x) { dst[x*4+0]=src[x*4+2]; dst[x*4+1]=src[x*4+1]; dst[x*4+2]=src[x*4+0]; dst[x*4+3]=src[x*4+3]; }
    }
    r->context->Unmap(r->staging,0); return S_OK;
}
extern "C" __declspec(dllexport) void __stdcall AuraD3D11Destroy(void* handle) { delete (Renderer*)handle; }
extern "C" __declspec(dllexport) void __stdcall AuraD3D11AdapterName(void* handle, wchar_t* out, UINT capacity) {
    if(!out||!capacity) return;
    const wchar_t* name=handle?((Renderer*)handle)->adapterName:L"Direct3D hardware adapter";
    wcsncpy_s(out,capacity,name,_TRUNCATE);
}
