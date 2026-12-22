"""Er0mangaSeg (mmseg ConvNeXt-tiny + UPerNet, 2 classes) in plain PyTorch.

Rebuilt from the configs inside the er0manga/er0mangademo Docker image
(configs/convnext/convnext_h.py and _base_/models/h_convnext.py) so it runs
without mmseg/mmcv. Weights: .third_party/er0manga/models/
er0mangaseg_convnext_1024.safetensors, converted from the image's checkpoint
with a restricted unpickler (tensors only). Used only to *suggest* bars on the
manual review page: on B&W pages it also marks black lettering, thick lines
and roof edges (2026-12-22: 54/65 real bars, 152/277 false detections), so a
person accepts or erases every suggestion. Inference matches the mmseg test pipeline: keep-ratio resize so
the image fits 1024x1024, ImageNet mean/std on RGB, whole-image forward,
logits resized back to the page and argmaxed. Class 1 is "bar".
"""
from __future__ import annotations

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from safetensors.torch import load_file

MEAN = torch.tensor([123.675, 116.28, 103.53]).view(1, 3, 1, 1)
STD = torch.tensor([58.395, 57.12, 57.375]).view(1, 3, 1, 1)


class LayerNorm2d(nn.LayerNorm):
    """Layer norm over channels of an NCHW map (mmpretrain LN2d, eps 1e-6)."""

    def __init__(self, channels):
        super().__init__(channels, eps=1e-6)

    def forward(self, x):
        return F.layer_norm(x.permute(0, 2, 3, 1), self.normalized_shape, self.weight, self.bias,
                            self.eps).permute(0, 3, 1, 2)


class Block(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.depthwise_conv = nn.Conv2d(c, c, 7, padding=3, groups=c)
        self.norm = nn.LayerNorm(c, eps=1e-6)
        self.pointwise_conv1 = nn.Linear(c, 4 * c)
        self.pointwise_conv2 = nn.Linear(4 * c, c)
        self.gamma = nn.Parameter(torch.ones(c))

    def forward(self, x):
        y = self.depthwise_conv(x).permute(0, 2, 3, 1)
        y = self.pointwise_conv2(F.gelu(self.pointwise_conv1(self.norm(y))))
        return x + (self.gamma * y).permute(0, 3, 1, 2)


class ConvNeXt(nn.Module):
    def __init__(self, depths=(3, 3, 9, 3), dims=(96, 192, 384, 768)):
        super().__init__()
        self.downsample_layers = nn.ModuleList([nn.Sequential(nn.Conv2d(3, dims[0], 4, 4), LayerNorm2d(dims[0]))])
        for i in range(1, 4):
            self.downsample_layers.append(nn.Sequential(LayerNorm2d(dims[i - 1]), nn.Conv2d(dims[i - 1], dims[i], 2, 2)))
        self.stages = nn.ModuleList([nn.Sequential(*[Block(dims[i]) for _ in range(depths[i])]) for i in range(4)])
        for i in range(4):
            self.add_module(f"norm{i}", LayerNorm2d(dims[i]))

    def forward(self, x):
        outs = []
        for i in range(4):
            x = self.stages[i](self.downsample_layers[i](x))
            outs.append(getattr(self, f"norm{i}")(x))
        return outs


class ConvModule(nn.Module):
    def __init__(self, cin, cout, k):
        super().__init__()
        self.conv = nn.Conv2d(cin, cout, k, padding=k // 2, bias=False)
        self.bn = nn.BatchNorm2d(cout)

    def forward(self, x):
        return F.relu(self.bn(self.conv(x)))


def _up(x, size):
    return F.interpolate(x, size=size, mode="bilinear", align_corners=False)


class UPerHead(nn.Module):
    def __init__(self, ins=(96, 192, 384, 768), ch=512, scales=(1, 2, 3, 6), classes=2):
        super().__init__()
        self.psp_modules = nn.ModuleList([nn.Sequential(nn.AdaptiveAvgPool2d(s), ConvModule(ins[-1], ch, 1)) for s in scales])
        self.bottleneck = ConvModule(ins[-1] + len(scales) * ch, ch, 3)
        self.lateral_convs = nn.ModuleList([ConvModule(c, ch, 1) for c in ins[:-1]])
        self.fpn_convs = nn.ModuleList([ConvModule(ch, ch, 3) for _ in ins[:-1]])
        self.fpn_bottleneck = ConvModule(len(ins) * ch, ch, 3)
        self.conv_seg = nn.Conv2d(ch, classes, 1)

    def forward(self, feats):
        top = feats[3]
        psp = [top] + [_up(m(top), top.shape[2:]) for m in self.psp_modules]
        laterals = [conv(feats[i]) for i, conv in enumerate(self.lateral_convs)] + [self.bottleneck(torch.cat(psp, 1))]
        for i in range(3, 0, -1):
            laterals[i - 1] = laterals[i - 1] + _up(laterals[i], laterals[i - 1].shape[2:])
        outs = [self.fpn_convs[i](laterals[i]) for i in range(3)] + [laterals[3]]
        outs = [outs[0]] + [_up(o, outs[0].shape[2:]) for o in outs[1:]]
        return self.conv_seg(self.fpn_bottleneck(torch.cat(outs, 1)))


class Er0mangaSeg(nn.Module):
    def __init__(self):
        super().__init__()
        self.backbone = ConvNeXt()
        self.decode_head = UPerHead()

    def forward(self, x):
        return self.decode_head(self.backbone(x))


def load(weights: str, device: str = "cuda") -> Er0mangaSeg:
    state = {k: v for k, v in load_file(weights).items()
             if not k.startswith("auxiliary_head") and not k.endswith("num_batches_tracked")}
    model = Er0mangaSeg()
    model.load_state_dict(state, strict=True)  # strict: every rebuilt layer must match a trained weight
    return model.eval().to(device)


@torch.no_grad()
def predict(model: Er0mangaSeg, rgb: np.ndarray, device: str = "cuda") -> tuple[np.ndarray, np.ndarray]:
    """Return (bar mask bool HxW, bar probability float HxW) for an RGB page."""
    h, w = rgb.shape[:2]
    scale = min(1024 / max(h, w), 1024 / min(h, w))
    nh, nw = int(h * scale + 0.5), int(w * scale + 0.5)
    x = torch.from_numpy(np.ascontiguousarray(rgb)).permute(2, 0, 1)[None].float()
    x = F.interpolate(x, size=(nh, nw), mode="bilinear", align_corners=False)
    x = ((x - MEAN) / STD).to(device)
    logits = _up(model(x), (h, w))
    prob = logits.softmax(1)[0, 1].float().cpu().numpy()
    return prob > 0.5, prob
