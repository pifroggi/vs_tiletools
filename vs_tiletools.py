
# Script by pifroggi https://github.com/pifroggi/vs_tiletools
# or tepete and pifroggi on Discord

import json
import random
import vapoursynth as vs
from numbers import Real

core        = vs.core
fb_modes    = {"repeat", "mirror", "fillmargins", "fixborders"}
cv_modes    = {"telea", "ns", "fsr"}
markdup_reg = {}
markdup_id  = 1

def _basic_expr(clips, expr, format=None):
    # backend for basic exprs supported by std.Expr
    if hasattr(core, "akarin"):
        return core.akarin.Expr(clips, expr, format=format)
    else:
        return core.std.Expr(clips, expr, format=format)

def _advanced_expr(clips, expr, format=None):
    # backend for advanced exprs not possible with std.Expr
    return core.akarin.Expr(clips, expr, format=format)

def _check_modulus(value, subsampling, parameter, function_name, clip_format):
    if subsampling > 1 and value % subsampling != 0:
        raise ValueError(f"vs_tiletools.{function_name}: {parameter} must be a multiple of {subsampling} for format {clip_format.name} due to chroma subsampling.")

def _normalize_color(mode, clip_format, function_name):
    # none lets addborders pick format appropriate black
    if mode is None or (isinstance(mode, str) and mode in {"black", "none", "None"}):
        return None

    # get values
    if isinstance(mode, Real):
        raw_vals = [float(mode)]
    elif isinstance(mode, (list, tuple)) and len(mode) > 0 and all(isinstance(v, Real) for v in mode):
        raw_vals = [float(v) for v in mode]
    else:
        return False

    num_planes  = clip_format.num_planes
    sample_type = clip_format.sample_type

    # broadcast single value across planes
    if len(raw_vals) < num_planes:
        raw_vals = raw_vals + [raw_vals[-1]] * (num_planes - len(raw_vals))
    elif len(raw_vals) > num_planes:
        raise ValueError(f"vs_tiletools.{function_name}: Too many color values for the input format.")

    # check if color is in 8bit range
    if not all(0.0 <= v <= 255.0 for v in raw_vals):
        raise ValueError(f"vs_tiletools.{function_name}: Color values must be in range 0–255.")

    # convert 8bit values to input clip range
    if sample_type == vs.INTEGER:
        dst_max = (1 << clip_format.bits_per_sample) - 1
        return [int(round(v * dst_max / 255.0)) for v in raw_vals]
    if sample_type == vs.FLOAT:
        if clip_format.color_family == vs.YUV:
            return [raw_vals[0] / 255.0, *[(v - 128.0) / 256.0 for v in raw_vals[1:]]]
        return [v / 255.0 for v in raw_vals]
    
    # return false if not a color
    return False

def _backshift(c, n):
    # generates a list of clips, each one shifted backwards
    shifts = [c]
    for cur in range(1, n + 1):
        shifts.append(c.std.DuplicateFrames([0] * cur)[:-cur])
    return shifts

def _maskedmerge(clipa, clipb, mask):
    # makes maskedmerge work on half float formats
    clipa_format = clipa.format
    if clipa_format.sample_type == vs.FLOAT and clipa_format.bits_per_sample == 16 and vs.__version__.release_major < 78:  # use expr for float16 on older vapoursynth versions
        if clipa_format.num_planes > 1:
            if mask.format.color_family == vs.GRAY and (clipa_format.subsampling_w or clipa_format.subsampling_h):  # support subsampling
                w = clipa.width  >> clipa_format.subsampling_w
                h = clipa.height >> clipa_format.subsampling_h
                mask_sub = core.resize.Point(mask, width=w, height=h)
                mask = core.std.ShufflePlanes([mask, mask_sub, mask_sub], planes=[0, 0, 0], colorfamily=clipa_format.color_family)
            else:
                mask = core.std.ShufflePlanes(mask, planes=[0] * clipa_format.num_planes, colorfamily=clipa_format.color_family)
        return _basic_expr([clipa, clipb, mask], expr=["x 1 z - * y z * +"])
    return core.std.MaskedMerge(clipa, clipb, mask, first_plane=True)

def _wrap(clip, left=0, right=0, top=0, bottom=0, region="pad"):
    # wrap pixels around to create periodic tiling
    if region == "fill":
        clip = core.std.Crop(clip, left=left, right=right, top=top, bottom=bottom)
    elif region != "pad":
        raise ValueError("Region must be 'pad' or 'fill'.")

    clip_w      = clip.width
    clip_h      = clip.height
    tile_l      = (left   + clip_w - 1) // clip_w
    tile_r      = (right  + clip_w - 1) // clip_w
    tile_t      = (top    + clip_h - 1) // clip_h
    tile_b      = (bottom + clip_h - 1) // clip_h
    crop_l      = tile_l * clip_w - left
    crop_r      = tile_r * clip_w - right
    crop_t      = tile_t * clip_h - top
    crop_b      = tile_b * clip_h - bottom

    out = clip
    if tile_l or tile_r:
        out = core.std.StackHorizontal([out] * (tile_l + 1 + tile_r))
    if tile_t or tile_b:
        out = core.std.StackVertical([out] * (tile_t + 1 + tile_b))
    return core.std.Crop(out, left=crop_l, right=crop_r, top=crop_t, bottom=crop_b)

def _fillborders_core(clip, left=0, right=0, top=0, bottom=0, mode="mirror", pad=False):
    # uses fillborders optionally for padding
    width  = clip.width
    height = clip.height
    
    # original fillborders behaviour
    if not pad:
        return core.fb.FillBorders(clip, left=left, right=right, top=top, bottom=bottom, mode=mode)

    # fillborders plugin doesn't support larger padding for mirror
    if mode != "mirror" or (left <= width  and right <= width  and top <= height and bottom <= height):
        clip = core.std.AddBorders(clip, left=left, right=right, top=top, bottom=bottom)
        return core.fb.FillBorders(clip, left=left, right=right, top=top, bottom=bottom, mode=mode)
    
    # for mirror mode if requested padding is too large, do pingpong steps
    while left or right or top or bottom:
        step_l = min(left,   width)
        step_r = min(right,  width)
        step_t = min(top,    height)
        step_b = min(bottom, height)
        clip = core.std.AddBorders(clip, left=step_l, right=step_r, top=step_t, bottom=step_b)
        clip = core.fb.FillBorders(clip, left=step_l, right=step_r, top=step_t, bottom=step_b, mode=mode)
        left   -= step_l
        right  -= step_r
        top    -= step_t
        bottom -= step_b
        width  *= 2
        height *= 2
    return clip

def _fillborders(clip, left=0, right=0, top=0, bottom=0, mode="mirror", region="pad"):
    # fixes fillborders broken modes
    if region not in ("pad", "fill"):
        raise ValueError('Region must be "pad" or "fill".')
    clip_format = clip.format
    
    # fillmargins is broken with lower than 12bit
    broken_fillmargins = mode == "fillmargins" and  (clip_format.sample_type == vs.INTEGER and clip_format.bits_per_sample  < 12)
    # fixborders is broken in RGB or with integers other than 16bit or with float 16bit
    broken_fixborders  = mode == "fixborders"  and ((clip_format.sample_type == vs.INTEGER and clip_format.bits_per_sample != 16) or (clip_format.sample_type == vs.FLOAT and clip_format.bits_per_sample == 16) or clip_format.color_family == vs.RGB)
    
    # if not broken mode use directly
    if not (broken_fillmargins or broken_fixborders):
        return _fillborders_core(clip, left=left, right=right, top=top, bottom=bottom, mode=mode, pad=region=="pad")
    
    # find working format
    rgb_to_yuv  = mode == "fixborders" and clip_format.color_family == vs.RGB
    family      = vs.YUV if rgb_to_yuv else clip_format.color_family
    bits        = 32 if clip_format.sample_type == vs.FLOAT else 16  # promote to highest bits
    proc_format = core.query_video_format(family, clip_format.sample_type, bits, clip_format.subsampling_w, clip_format.subsampling_h)
    
    # convert, fillborders, convert back
    clip_fill = core.resize.Point(clip, format=proc_format.id, **({"matrix_s": "709"} if rgb_to_yuv else {}))
    clip_fill = _fillborders_core(clip_fill, left=left, right=right, top=top, bottom=bottom, mode=mode, pad=region=="pad")
    clip_fill = core.resize.Point(clip_fill, format=clip_format.id)
    if not rgb_to_yuv:  # if no rgb to yuv conversion was needed, masking to protect inner values is not needed
        return clip_fill
    
    # keep original values inside, use filled border outside
    if region == "pad":
        clip = core.std.AddBorders(clip, left=left, right=right, top=top, bottom=bottom)
    mask_format = core.query_video_format(vs.GRAY, clip_format.sample_type, clip_format.bits_per_sample, 0, 0)
    mask = core.std.BlankClip(clip, format=mask_format.id, width=clip.width - left - right, height=clip.height - top - bottom, color=0, keep=True)
    whit = 1.0 if mask_format.sample_type == vs.FLOAT else (1 << mask_format.bits_per_sample) - 1
    mask = core.std.AddBorders(mask, left=left, right=right, top=top, bottom=bottom, color=whit)
    return _maskedmerge(clip, clip_fill, mask)

def _cv_inpaint(clip, left=0, right=0, top=0, bottom=0, mode="telea", region="pad", radius=3):
    if not (isinstance(region, vs.VideoNode)or region in ("pad", "fill")):
        raise ValueError('Region must be "pad", "fill", or a mask clip.')
    clip_format = clip.format
    
    # select inpaint mode
    if mode == "telea":
        inpaint = lambda c, m: core.cv_inpaint.InpaintTelea(c, m, radius=radius)
    elif mode == "ns":
        inpaint = lambda c, m: core.cv_inpaint.InpaintNS(c, m, radius=radius)
    elif mode == "fsr":
        inpaint = lambda c, m: core.cv_inpaint.InpaintFSR(c, m)
    elif mode == "shiftmap":
        inpaint = lambda c, m: core.cv_inpaint.InpaintShiftmap(c, m)
    
    # provide own mask
    if isinstance(region, vs.VideoNode):
        mask = region
    # create mask
    else:
        mask_width  = clip.width
        mask_height = clip.height
        if region == "fill":
            mask_width  -= left + right
            mask_height -= top + bottom
        
        mask = core.std.BlankClip(clip, format=vs.GRAY8, width=mask_width, height=mask_height, color=0, keep=True)
        mask = core.std.AddBorders(mask, left=left, right=right, top=top, bottom=bottom, color=255)

    # if clip is rgb24 or gray8, no conversion is needed
    if clip_format.id == vs.RGB24 or clip_format.id == vs.GRAY8:
        if region == "pad":
            clip = core.std.AddBorders(clip, left=left, right=right, top=top, bottom=bottom)
        clip = inpaint(clip, mask)
        return clip
    
    clip_inpaint = clip
    
    # add 709 matrix prop for rgb roundtrip if input is yuv
    if clip_format.color_family == vs.YUV:
        clip_inpaint = core.std.SetFrameProps(clip_inpaint, _Matrix=vs.MATRIX_BT709)

    # convert to 8bit rgb or gray
    if clip_format.color_family == vs.GRAY:
        clip_inpaint = core.resize.Point(clip_inpaint, format=vs.GRAY8)
    elif clip_format.subsampling_w > 0 or clip_format.subsampling_h > 0:
        clip_inpaint = core.resize.Bilinear(clip_inpaint, format=vs.RGB24)  # usample chroma bilinear if subsampled
    else:
        clip_inpaint = core.resize.Point(clip_inpaint, format=vs.RGB24)

    # pad clips
    if region == "pad":
        clip_inpaint = core.std.AddBorders(clip_inpaint, left=left, right=right, top=top, bottom=bottom)
        clip         = core.std.AddBorders(clip        , left=left, right=right, top=top, bottom=bottom)
    
    # inpaint
    clip_inpaint = inpaint(clip_inpaint, mask)
    
    # convert back
    if clip_format.color_family == vs.YUV:
        clip_inpaint = core.resize.Bilinear(clip_inpaint, format=clip_format.id, matrix_s="709")  # output props are from base clip so fixed matrix is okay here
    else:
        clip_inpaint = core.resize.Bilinear(clip_inpaint, format=clip_format.id)
    
    # keep original inside, use outpainted border outside
    mask_format = core.query_video_format(vs.GRAY, clip_format.sample_type, clip_format.bits_per_sample, 0, 0)
    mask = core.resize.Point(mask, format=mask_format.id, range_in_s="full")  # set range_in to avoid out of range values if this converts to float
    return _maskedmerge(clip, clip_inpaint, mask)

def _pad_core(clip, left=0, right=0, top=0, bottom=0, mode="mirror", write_props=False):
    # pads and optionally writes padprops
    
    left, right, top, bottom = int(left), int(right), int(top), int(bottom)
    clip_format = clip.format
    orig_w      = clip.width
    orig_h      = clip.height
    sub_w       = 1 << (clip_format.subsampling_w or 0)
    sub_h       = 1 << (clip_format.subsampling_h or 0)
    prop_key    = "tiletools_padprops"

    if min(left, right, top, bottom) < 0:
        raise ValueError("vs_tiletools.pad: Padding values cannot be negative.")

    # check subsampling
    _check_modulus(left,  sub_w, "Left padding",  "pad", clip_format)
    _check_modulus(right, sub_w, "Right padding", "pad", clip_format)
    _check_modulus(top,   sub_h, "Top padding",   "pad", clip_format)
    _check_modulus(bottom,sub_h, "Bottom padding","pad", clip_format)

    # if padding is 0, skip padding but still set props if true, so auto crop doesn't throw an error
    if not any((left, right, top, bottom)):
        out = clip

    # fillborder modes
    elif isinstance(mode, str) and mode in fb_modes:
        out = _fillborders(clip, left=left, right=right, top=top, bottom=bottom, mode=mode, region="pad")

    # outpaint modes
    elif isinstance(mode, str) and mode in cv_modes:
        out = _cv_inpaint(clip,  left=left, right=right, top=top, bottom=bottom, mode=mode, region="pad")

    # wrap padding
    elif isinstance(mode, str) and mode == "wrap":
        out = _wrap(clip, left=left, right=right, top=top, bottom=bottom, region="pad")

    # solid color
    else:
        color = _normalize_color(mode, clip_format, "pad")
        if color is False:
            raise TypeError("vs_tiletools.pad: Mode must be 'mirror', 'wrap', 'repeat', 'fillmargins', 'fixborders', 'telea', 'ns', 'fsr', 'black', or custom color values [128, 128, 128].")
        out = core.std.AddBorders(clip, left=left, right=right, top=top, bottom=bottom, color=color)

    # pad props for auto crop
    if write_props:
        cfg = dict(orig_w=int(orig_w), orig_h=int(orig_h), pad_l=int(left), pad_r=int(right), pad_t=int(top), pad_b=int(bottom))
        cfg_str = json.dumps(cfg, separators=(",", ":"))
        return core.std.SetFrameProp(out, prop=prop_key, data=[cfg_str])
    return out

def _extend_core(clip, start=0, end=0, length=None, mode="mirror", write_props=False):
    if length is not None and (start or end):
        raise ValueError("vs_tiletools.extend: Use either start and end to add that number of frames, or length to pad to an absolute length.")
    if length is not None and length < 1:
        raise ValueError("vs_tiletools.extend: Length must be at least 1.")
    if length is not None and length < clip.num_frames:
        raise ValueError("vs_tiletools.extend: Length can not be shorter than the input clip.")
    if start < 0 or end < 0:
        raise ValueError("vs_tiletools.extend: Start or end can not be negative.")

    # determine how many frames to add
    if length is not None:
        add_start = 0
        add_end   = max(0, length - clip.num_frames)
    else:
        add_start = int(start)
        add_end   = int(end)

    color_props = ['_Matrix','_Transfer','_Primaries', '_ChromaLocation','_SARNum','_SARDen','_FieldBased', '_Range' if vs.__version__.release_major >= 74 else '_ColorRange']
    prop_key    = "tiletools_extendprops"
    pad_mode    = mode
    out         = clip

    def _end_pad(clip, n):
        # mirror clip
        if pad_mode == "mirror":
            if clip.num_frames == 1:
                return core.std.Loop(clip, times=n)
            reverse  = core.std.Reverse(clip[:-1])  # trim to avoid duplicates
            forward  = clip[1:]                     # trim to avoid duplicates
            pingpong = reverse + forward
            repeats  = (n + pingpong.num_frames - 1) // max(1, pingpong.num_frames)
            return (pingpong * repeats)[:n]
        
        # loop clip
        if pad_mode == "loop":
            if clip.num_frames == 1:
                return core.std.Loop(clip, times=n)
            repeats = (n + clip.num_frames - 1) // max(1, clip.num_frames)
            return (clip * repeats)[:n]
        
        # repeat last frame
        if pad_mode == "repeat":
            last = core.std.Trim(clip, first=clip.num_frames - 1, length=1)
            return core.std.Loop(last, times=n)
        
        # solid color
        color = _normalize_color(pad_mode, clip.format, "extend")
        if color is False:
            raise ValueError("vs_tiletools.extend: Mode must be 'mirror', 'loop', 'repeat', 'black', or a custom color like [128, 128, 128].")
        blank = core.std.BlankClip(clip=clip, length=n, color=color, keep=True)
        last1 = core.std.Trim(clip, first=clip.num_frames - 1, length=1)
        return core.std.CopyFrameProps(blank, last1, props=color_props) # props could be needed for format convertions

    def _start_pad(clip, n):
        # mirror clip
        if pad_mode == "mirror":
            if clip.num_frames == 1:
                return core.std.Loop(clip, times=n)
            forward  = clip[1:]                     # trim to avoid duplicates
            reverse  = core.std.Reverse(clip[:-1])  # trim to avoid duplicates
            pingpong = forward + reverse
            repeats  = (n + pingpong.num_frames - 1) // max(1, pingpong.num_frames)
            trimmed  = (pingpong * repeats)[:n]
            return core.std.Reverse(trimmed)
        
        # loop clip
        if pad_mode == "loop":
            if clip.num_frames == 1:
                return core.std.Loop(clip, times=n)
            repeats = (n + clip.num_frames - 1) // max(1, clip.num_frames)
            looped  = clip * repeats
            return core.std.Trim(looped, first=looped.num_frames - n, length=n)
        
        # repeat first frame
        if pad_mode == "repeat":
            first = core.std.Trim(clip, first=0, length=1)
            return core.std.Loop(first, times=n)
        
        # solid color
        color = _normalize_color(pad_mode, clip.format, "extend")
        if color is False:
            raise ValueError("vs_tiletools.extend: Mode must be 'mirror', 'loop', 'repeat', 'black', or a custom color like [128, 128, 128].")
        blank = core.std.BlankClip(clip=clip, length=n, color=color, keep=True)
        first1 = core.std.Trim(clip, first=0, length=1)
        return core.std.CopyFrameProps(blank, first1, props=color_props) # props could be needed for format convertions
    
    # pad
    if add_start > 0:
        head = _start_pad(clip, add_start)
        out  = head + out
    if add_end > 0:
        tail = _end_pad(clip, add_end)
        out  = out + tail

    # set frame props for autotrim
    if write_props:
        cfg = dict(start_pad=int(add_start), end_pad=int(add_end))
        cfg_str = json.dumps(cfg, separators=(",", ":"))
        return core.std.SetFrameProp(out, prop=prop_key, data=[cfg_str])
    return out
    
    
def pad(clip: vs.VideoNode, left: int = 0, right: int = 0, top: int = 0, bottom: int = 0, mode: str | float | list[float] = "mirror") -> vs.VideoNode:
    """Pads a clip with various padding modes.

    Args:
        clip: Clip to be padded. Any format.
        left: Left padding amount in pixels.
        right: Right padding amount in pixels.
        top: Top padding amount in pixels.
        bottom: Bottom padding amount in pixels.
        mode: Padding mode can be `mirror`, `wrap`, `repeat`, `fillmargins`, `fixborders`, `telea`, `ns`, `fsr`, `black`, or a custom color
            in 8-bit scale `[128, 128, 128]`.
    """
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.pad: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.pad: Clip must have constant format and dimensions.")

    # pad
    return _pad_core(clip, left=left, right=right, top=top, bottom=bottom, mode=mode, write_props=True)
    
    
def crop(clip: vs.VideoNode, left: int | None = None, right: int | None = None, top: int | None = None, bottom: int | None = None) -> vs.VideoNode:
    """Automatically crops padding added by `pad()` or `mod()`, even if the clip was since resized.

    Args:
        clip: Padded clip. Any format.
        left: Manual mode: Left crop amount in pixels. `None` means auto-detect.
        right: Manual mode: Right crop amount in pixels. `None` means auto-detect.
        top: Manual mode: Top crop amount in pixels. `None` means auto-detect.
        bottom: Manual mode: Bottom crop amount in pixels. `None` means auto-detect.
        
            Manual mode is enabled if you provide any of `left`, `right`, `top`, or `bottom`.
    """
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.crop: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.crop: Clip must have constant format and dimensions.")

    clip_format = clip.format
    width       = clip.width
    height      = clip.height
    sub_w       = 1 << (clip_format.subsampling_w or 0)
    sub_h       = 1 << (clip_format.subsampling_h or 0)
    prop_key    = "tiletools_padprops"
    manual      = any(v is not None for v in (left, right, top, bottom))

    # manual crop
    if manual:
        left   = 0 if left   is None else int(left)
        right  = 0 if right  is None else int(right)
        top    = 0 if top    is None else int(top)
        bottom = 0 if bottom is None else int(bottom)
        if min(left, right, top, bottom) < 0:
            raise ValueError("vs_tiletools.crop: Crop values can not be negative.")

    # auto crop
    else:
        f0 = clip.get_frame(0)
        if prop_key not in f0.props:
            raise KeyError("vs_tiletools.crop: Clip has no pad props. Did you pass the right clip? Were frame props deleted? You can also crop manually.")

        # stored pad props
        raw    = f0.props[prop_key]
        cfg    = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
        orig_w = int(cfg["orig_w"])
        orig_h = int(cfg["orig_h"])
        pad_l  = int(cfg["pad_l"])
        pad_r  = int(cfg["pad_r"])
        pad_t  = int(cfg["pad_t"])
        pad_b  = int(cfg["pad_b"])

        # scale to current dimensions
        padded_width  = orig_w + pad_l + pad_r
        padded_height = orig_h + pad_t + pad_b
        scale_x       = width  / padded_width
        scale_y       = height / padded_height
        left          = int(round(pad_l * scale_x))
        right         = int(round(pad_r * scale_x))
        top           = int(round(pad_t * scale_y))
        bottom        = int(round(pad_b * scale_y))

    # if pad is 0, just remove the props and return
    if not any((left, right, top, bottom)):
        return core.std.RemoveFrameProps(clip, props=[prop_key])

    # check subsampling
    _check_modulus(left,   sub_w, "Left crop",   "crop", clip_format)
    _check_modulus(right,  sub_w, "Right crop",  "crop", clip_format)
    _check_modulus(top,    sub_h, "Top crop",    "crop", clip_format)
    _check_modulus(bottom, sub_h, "Bottom crop", "crop", clip_format)

    # frame bounds
    if left + right >= width or top + bottom >= height:
        raise ValueError(f"vs_tiletools.crop: Crop can not be larger than frame dimensions.")

    # crop
    clip = core.std.Crop(clip, left=left, right=right, top=top, bottom=bottom)
    return core.std.RemoveFrameProps(clip, props=[prop_key])


def mod(clip: vs.VideoNode, modulus: int | list[int] = 64, mode: str | float | list[float] = "mirror") -> vs.VideoNode:
    """Pads or crops a clip so width and height are multiples of the given modulus.

    Args:
        clip: Source clip. Any format.
        modulus: Dimensions will be a multiple of this value. Can be a single value, or a pair for width and height `[64, 32]`.
        mode: Mode to reach the next upper multiple via padding can be `mirror`, `wrap`, `repeat`, `fillmargins`, `fixborders`, `telea`, `ns`,
            `fsr`, `black`, a custom color in 8-bit scale `[128, 128, 128]`, or `discard` to crop to the next lower multiple.
    """
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.mod: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.mod: Clip must have constant format and dimensions.")
    if isinstance(modulus, (tuple, list)):
        if len(modulus) != 2:
            raise ValueError("vs_tiletools.mod: Modulus must be a single value, or a pair for width and height [64, 32].")
        mod_w, mod_h = int(modulus[0]), int(modulus[1])
    else:
        mod_w = mod_h = int(modulus)
    if mod_w < 1 or mod_h < 1:
        raise ValueError("vs_tiletools.mod: Modulus needs to be at least 1.")

    clip_format = clip.format
    width       = clip.width
    height      = clip.height
    sub_w       = 1 << (clip_format.subsampling_w or 0)
    sub_h       = 1 << (clip_format.subsampling_h or 0)

    # make sure modulus works with chroma subsampling
    _check_modulus(mod_w, sub_w, "Modulus", "mod", clip_format)
    _check_modulus(mod_h, sub_h, "Modulus", "mod", clip_format)

    # crop to next lower multiple
    if isinstance(mode, str) and mode == "discard":
        if width < mod_w or height < mod_h:
            raise ValueError("vs_tiletools.mod: In discard mode, modulus can not be larger than frame dimensions.")
        
        crop_r = width  % mod_w
        crop_b = height % mod_h
        if not any((crop_r, crop_b)):
            return clip
        return core.std.Crop(clip, right=crop_r, bottom=crop_b)

    # check if pad mode is valid
    if not ((isinstance(mode, str) and (mode in fb_modes or mode in cv_modes or mode == "wrap")) or (_normalize_color(mode, clip_format, "mod") is not False)):
        raise TypeError("vs_tiletools.mod: Mode must be 'mirror', 'wrap', 'repeat', 'fillmargins', 'fixborders', 'telea', 'ns', 'fsr', 'black', custom color values [128, 128, 128], or 'discard'.")

    # pad to next upper multiple
    pad_w  = (-width)  % mod_w
    pad_h  = (-height) % mod_h
    return _pad_core(clip, right=pad_w, bottom=pad_h, mode=mode, write_props=True)  # call even if pad is 0, so props are written and auto crop still works 


def inpaint(clip: vs.VideoNode, mask: vs.VideoNode, mode: str = "telea", radius: int = 3) -> vs.VideoNode:
    """Inpaints areas in a clip based on a mask with various inpainting modes.

    Args:
        clip: Clip to be inpainted. Any format.
        mask: Black and white mask clip where white means inpainting. Can be a single frame long, or longer and different each
            frame. If too short, the last frame will be looped. Can be any format and doesn't have to match the base clip.
        mode: Inpainting mode can be `telea`, `ns`, `fsr`, or `shiftmap`.
        radius: How many pixels to include in the inpainting calculation for each pixel. Higher is slower. Only affects the `telea` and `ns` modes.
    """
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.inpaint: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.inpaint: Clip must have constant format and dimensions.")
    if not isinstance(mask, vs.VideoNode):
        raise TypeError("vs_tiletools.inpaint: Mask must be a vapoursynth clip.")
    if mask.format.id == vs.PresetVideoFormat.NONE or mask.width == 0 or mask.height == 0:
        raise TypeError("vs_tiletools.inpaint: Mask must have constant format and dimensions.")
    if clip.width != mask.width or clip.height != mask.height:
        raise TypeError("vs_tiletools.inpaint: Clip and Mask must have the same dimensions.")

    # prepare mask
    if mask.format.color_family != vs.GRAY:
        mask = core.std.ShufflePlanes(mask, 0, vs.GRAY)
    if mask.format.id != vs.GRAY8:
        mask = core.resize.Point(mask, format=vs.GRAY8, range_s="full")
    else:
        range_prop = "_Range" if vs.__version__.release_major >= 74 else "_ColorRange"
        mask = core.std.SetFrameProps(mask, **{range_prop: vs.RANGE_FULL})
    mask = core.std.BinarizeMask(mask)
    
    # loop last frame or trim to match clip length
    if clip.num_frames < mask.num_frames:
        mask = core.std.Trim(mask, length=clip.num_frames)
    elif clip.num_frames > mask.num_frames:
        if mask.num_frames == 1:
            mask = core.std.Loop(mask, times=clip.num_frames)
        else:
            last = core.std.Trim(mask, first=mask.num_frames - 1, length=1)
            mask = mask + core.std.Loop(last, times=clip.num_frames - mask.num_frames)

    # inpaint
    if isinstance(mode, str) and (mode in cv_modes or mode == "shiftmap"):
        return _cv_inpaint(clip, mode=mode, region=mask, radius=radius)
    else:
        raise TypeError("vs_tiletools.inpaint: Mode must be 'telea', 'ns', 'fsr', or 'shiftmap'.")


def fill(clip: vs.VideoNode, left: int = 0, right: int = 0, top: int = 0, bottom: int = 0, mode: str | float | list[float] = "mirror") -> vs.VideoNode:
    """Fills the borders of a clip with various filling modes. Basically padding, but inwards.

    Args:
        clip: Clip to be filled. Any format.
        left: Left fill amount in pixels.
        right: Right fill amount in pixels.
        top: Top fill amount in pixels.
        bottom: Bottom fill amount in pixels.
        mode: Filling mode can be `mirror`, `wrap`, `repeat`, `fillmargins`, `fixborders`, `telea`, `ns`, `fsr`, `black`, or a custom color
            in 8-bit scale `[128, 128, 128]`.
    """
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.fill: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.fill: Clip must have constant format and dimensions.")
        
    left, right, top, bottom = int(left), int(right), int(top), int(bottom)
    clip_format = clip.format
    width       = clip.width
    height      = clip.height
    sub_w       = 1 << (clip_format.subsampling_w or 0)
    sub_h       = 1 << (clip_format.subsampling_h or 0)

    if min(left, right, top, bottom) < 0:
        raise ValueError("vs_tiletools.fill: Fill amount can not be negative.")
    if left + right >= width or top + bottom >= height:
        raise ValueError("vs_tiletools.fill: Fill amount must be smaller than clip dimensions.")
    if mode == "mirror" and (width < 2 * left or width < 2 * right or height < 2 * top or height < 2 * bottom):
        raise ValueError("vs_tiletools.fill: Fill amount must be less than half of the clip dimensions for mode 'mirror'.")

    # check subsampling
    _check_modulus(left,  sub_w, "Left fill amount",  "fill", clip_format)
    _check_modulus(right, sub_w, "Right fill amount", "fill", clip_format)
    _check_modulus(top,   sub_h, "Top fill amount",   "fill", clip_format)
    _check_modulus(bottom,sub_h, "Bottom fill amount","fill", clip_format)

    # if fill amount is 0, skip filling
    if not any((left, right, top, bottom)):
        return clip

    # fillborder modes
    if isinstance(mode, str) and mode in fb_modes:
        return _fillborders(clip, left=left, right=right, top=top, bottom=bottom, mode=mode, region="fill")

    # outpaint modes
    if isinstance(mode, str) and mode in cv_modes:
        return _cv_inpaint(clip,  left=left, right=right, top=top, bottom=bottom, mode=mode, region="fill")

    # wrap filling
    if isinstance(mode, str) and mode == "wrap":
        return _wrap(clip,  left=left, right=right, top=top, bottom=bottom, region="fill")

    # solid color
    color = _normalize_color(mode, clip_format, "fill")
    if color is False:
        raise TypeError("vs_tiletools.fill: Mode must be 'mirror', 'wrap', 'repeat', 'fillmargins', 'fixborders', 'telea', 'ns', 'fsr', 'black', or custom color values [128, 128, 128].")
    clip = core.std.Crop(clip, left=left, right=right, top=top, bottom=bottom)
    return core.std.AddBorders(clip, left=left, right=right, top=top, bottom=bottom, color=color)


def autofill(clip: vs.VideoNode, left: int = 0, right: int = 0, top: int = 0, bottom: int = 0, offset: int = 0, color: list[float] = [0, 128, 128], tol: float | list[float] = 24, fill: str | float | list[float] = "mirror") -> vs.VideoNode:
    """Detects uniform colored borders (like letterboxes/pillarboxes) and fills them with various filling modes.

    Args:
        clip: Source clip. Only YUV formats are supported.
        left: Maximum left border fill amount in pixels.
        right: Maximum right border fill amount in pixels.
        top: Maximum top border fill amount in pixels.
        bottom: Maximum bottom border fill amount in pixels.
        offset: Offsets the detected fill area by an extra amount in pixels. Useful if the borders are slightly blurry.
            Does not offset sides that have detected 0 pixels.
        color: Source clip border color in 8-bit scale `[0, 128, 128]`.
        tol: Tolerance to account for fluctuations in border color. Can be a single value or a list `[24, 24, 24]`.
        fill: Filling mode can be `mirror`, `repeat`, `fillmargins`, `fixborders`, `telea`, `ns`, `fsr`, `black`, or a custom color
            in 8-bit scale `[128, 128, 128]`.
    """
    
    # checks
    left, right, top, bottom, offset = map(int, (left, right, top, bottom, offset))
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.autofill: Clip must be a vapoursynth clip.")
    clip_format = clip.format
    if clip_format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.autofill: Clip must have constant format and dimensions.")
    if clip_format.color_family != vs.YUV:
        raise ValueError("vs_tiletools.autofill: Clip must be in YUV format.")
    if not all(0.0 <= v <= 255.0 for v in color):
        raise ValueError("vs_tiletools.autofill: Color values must be in range 0–255.")
    
    # normalize tol
    num_planes = clip_format.num_planes
    if isinstance(tol, Real):
        tol = [float(tol)]
    elif isinstance(tol, (list, tuple)) and len(tol) > 0 and all(isinstance(v, Real) for v in tol):
        tol = [float(v) for v in tol]
    else:
        raise ValueError("vs_tiletools.autofill: Tolerance must be a single value or a list [16, 16, 16].")
    if len(tol) < num_planes:
        tol = tol + [tol[-1]] * (num_planes - len(tol))
    elif len(tol) > num_planes:
        raise ValueError("vs_tiletools.autofill: Too many tolerance values for the input format.")
    if not all(t >= 0 for t in tol):
        raise ValueError("vs_tiletools.autofill: Tolerance can not be negative.")
    tol_y, tol_u, tol_v = tol

    # checks
    if min(left, right, top, bottom) < 0:
        raise ValueError("vs_tiletools.autofill: Max fill values can not be negative.")
    if left + right >= clip.width or top + bottom >= clip.height:
        raise ValueError("vs_tiletools.autofill: Max fill values must be smaller than clip dimensions.")
    if not any((left, right, top, bottom)):
        return clip
    
    # check autocrop version
    if "ref_color" not in core.acrop.CropValues.signature:
        raise RuntimeError("vs_tiletools.autofill: You have an old incompatible version of autocrop installed. Please remove the plugin manually, then do 'pip install -U vapoursynth-autocrop' to install a compatible version.")
    
    # check subsampling
    sub_w = 1 << (clip_format.subsampling_w or 0)
    sub_h = 1 << (clip_format.subsampling_h or 0)
    _check_modulus(left,        sub_w, "Left maximum",   "autofill", clip_format)
    _check_modulus(right,       sub_w, "Right maximum",  "autofill", clip_format)
    _check_modulus(top,         sub_h, "Top maximum",    "autofill", clip_format)
    _check_modulus(bottom,      sub_h, "Bottom maximum", "autofill", clip_format)
    _check_modulus(abs(offset), sub_w, "Offset",         "autofill", clip_format)
    _check_modulus(abs(offset), sub_h, "Offset",         "autofill", clip_format)

    # convert 16bit float to 32bit float for autocrop detection
    detect = clip
    if clip_format.sample_type == vs.FLOAT and clip_format.bits_per_sample != 32:
        detect_format = core.query_video_format(clip_format.color_family, vs.FLOAT, 32, clip_format.subsampling_w, clip_format.subsampling_h)
        detect = core.resize.Point(clip, format=detect_format.id)

    # compute fill amount
    y, u, v = map(float, color)
    if detect.format.sample_type == vs.FLOAT:
        ref_color           = [y / 255.0, (u - 128.0) / 256.0, (v - 128.0) / 256.0]
        max_color_deviation = [min(tol_y, 255.0) / 255.0, min(tol_u, 255.0) / 256.0, min(tol_v, 255.0) / 256.0]
    else:
        bits                = detect.format.bits_per_sample
        scale               = 1 << (bits - 8)
        sample_max          = (1 << bits) - 1
        ref_color           = [y * scale, u * scale, v * scale]
        max_color_deviation = [min(tol_y, 255.0) * scale / sample_max, min(tol_u, 255.0) * scale / sample_max, min(tol_v, 255.0) * scale / sample_max]
    detect = core.acrop.CropValues(detect, top=top, bottom=bottom, left=left, right=right, ref_color=ref_color, max_color_deviation=max_color_deviation)

    # fill mode or solid color
    fb = isinstance(fill, str) and fill in fb_modes
    cv = isinstance(fill, str) and fill in cv_modes
    if not fb and not cv:
        fill_color = _normalize_color(fill, clip_format, "autofill")
        if fill_color is False:
            raise TypeError("vs_tiletools.autofill: Fill must be 'mirror', 'repeat', 'fillmargins', 'fixborders', 'telea', 'ns', 'fsr', 'black', or custom color values [128, 128, 128].")

    def _fill(n, f):
        # get values
        p = f.props
        t = int(p.get('CropTopValue', 0))
        b = int(p.get('CropBottomValue', 0))
        l = int(p.get('CropLeftValue', 0))
        r = int(p.get('CropRightValue', 0))
        
        # shift fill by offset if not 0
        if offset:
            if t > 0: t = max(0, t + offset)
            if b > 0: b = max(0, b + offset)
            if l > 0: l = max(0, l + offset)
            if r > 0: r = max(0, r + offset)
    
        # fill
        if (t | b | l | r) == 0:
            return clip
        elif fb:
            return _fillborders(clip, left=l, right=r, top=t, bottom=b, mode=fill, region="fill")
        elif cv:
            return _cv_inpaint(clip,  left=l, right=r, top=t, bottom=b, mode=fill, region="fill")
        else:
            cropped = core.std.Crop(clip, left=l, right=r, top=t, bottom=b)
            return core.std.AddBorders(cropped, left=l, right=r, top=t, bottom=b, color=fill_color)
        
    return core.std.FrameEval(clip, _fill, prop_src=[detect], clip_src=[clip])


def croprandom(clip: vs.VideoNode, width: int = 256, height: int = 256, seed: int = 0) -> vs.VideoNode:
    """Crops to the given dimensions, but randomly repositions the crop window each frame.

    Args:
        clip: Source clip. Any format.
        width: Cropped output width in pixels.
        height: Cropped output height in pixels.
        seed: Seed used for deterministic crop randomization.
    """
    
    # checks
    width, height, seed = map(int, (width, height, seed))
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.croprandom: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.croprandom: Clip must have constant format and dimensions.")
    if clip.width < width or clip.height < height:
        raise ValueError("vs_tiletools.croprandom: Clip dimensions can not be smaller than crop width/height.")
    if width <= 0 or height <= 0:
        raise ValueError("vs_tiletools.croprandom: Crop width/height must be larger than 0.")
    clip_format = clip.format

    # check subsampling
    sub_w = 1 << (clip_format.subsampling_w or 0)
    sub_h = 1 << (clip_format.subsampling_h or 0)
    _check_modulus(width,  sub_w, "Crop width",  "croprandom", clip_format)
    _check_modulus(height, sub_h, "Crop height", "croprandom", clip_format)

    # crop with repositioned crop window each frame
    max_left = clip.width  - width
    max_top  = clip.height - height
    base     = core.std.BlankClip(clip, width=width, height=height, keep=True)

    def _crop(n) -> vs.VideoNode:
        rng  = random.Random(seed ^ (n * 0x9E3779B1))
        left = rng.randrange(0, max_left + 1, sub_w)
        top  = rng.randrange(0, max_top  + 1, sub_h)
        return core.std.CropAbs(clip, width=width, height=height, left=left, top=top)

    return core.std.FrameEval(base, _crop, clip_src=[clip])


def tile(clip: vs.VideoNode, width: int = 256, height: int = 256, overlap: int | list[int] = 16, padding: str | float | list[float] = "mirror") -> vs.VideoNode:
    """Splits a clip into tiles of fixed dimensions to reduce resource requirements. Outputs a clip with all tiles in order.
    All filters applied to the tiled clip should be spatial only.

    Args:
        clip: Clip to tile. Any format.
        width: Tile width of a single tile in pixels.
        height: Tile height of a single tile in pixels.
        overlap: Overlap from one tile to the next. When overlap is increased the tile size is not altered, so the amount
            of tiles per frame increases. Can be a single value or a pair for horizontal and vertical `[16, 32]`.
        padding: How to handle tiles that are smaller than tile size.  These can be padded with modes `mirror`, `wrap`,
            `repeat`, `fillmargins`, `fixborders`, `telea`, `ns`, `fsr`, `black`, a custom color in 8 bit scale `[128, 128, 128]`, or just
            discarded with `discard`.
    """
    
    # input checks
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.tile: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.tile: Clip must have constant format and dimensions.")
    if width <= 1 or height <= 1:
        raise ValueError("vs_tiletools.tile: Width and height must be positive.")

    # overlap checks
    if isinstance(overlap, (tuple, list)):
        overlap_width, overlap_height = int(overlap[0]), int(overlap[1])
    else:
        overlap_width = overlap_height = int(overlap)
    if overlap_width < 0 or overlap_height < 0:
        raise ValueError("vs_tiletools.tile: Overlap can not be negative.")
    if overlap_width * 2 > width or overlap_height * 2 > height:
        raise ValueError("vs_tiletools.tile: Overlap can not be larger than half the tile size.")

    clip_format = clip.format
    orig_width  = clip.width
    orig_height = clip.height
    stride_x    = width  - overlap_width
    stride_y    = height - overlap_height
    sub_w       = 1 << clip_format.subsampling_w
    sub_h       = 1 << clip_format.subsampling_h
    max_tiles   = 1024
    
    # subsampling checks
    _check_modulus(width, sub_w, "Width", "tile", clip_format)
    _check_modulus(height, sub_h, "Height", "tile", clip_format)
    _check_modulus(overlap_width, sub_w, "Overlap", "tile", clip_format)
    _check_modulus(overlap_height, sub_h, "Overlap", "tile", clip_format)

    # padding
    discard = isinstance(padding, str) and padding == "discard"
    if discard:
        # crop to discard tiles that are smaller than tile size
        if orig_width < width or orig_height < height:
            raise ValueError("vs_tiletools.tile: Tile size must be smaller than frame size.")
        tiles_x     = 1 + (orig_width  - width)  // stride_x
        tiles_y     = 1 + (orig_height - height) // stride_y
        num_tiles   = tiles_x * tiles_y
        if num_tiles > max_tiles:
            raise ValueError(f"vs_tiletools.tile: This would create {num_tiles} tiles per frame (max {max_tiles}). Reduce overlap or increase tile size.")
        used_width  = width  + (tiles_x - 1) * stride_x
        used_height = height + (tiles_y - 1) * stride_y
        crop_r      = orig_width  - used_width
        crop_b      = orig_height - used_height
        clip        = clip if (crop_r == 0 and crop_b == 0) else core.std.Crop(clip, right=crop_r, bottom=crop_b)
    else:
        if not ((isinstance(padding, str) and (padding in fb_modes or padding in cv_modes or padding == "wrap" or padding == "black")) or isinstance(padding, (Real, list, tuple))):
            raise TypeError("vs_tiletools.tile: Padding must be 'mirror', 'wrap', 'repeat', 'fillmargins', 'fixborders', 'telea', 'ns', 'fsr', 'discard', 'black', or color values [128, 128, 128].")
    
        # pad tiles that are smaller than tile size
        tiles_x          = 1 + (0 if orig_width  <= width  else (orig_width  - width  + stride_x - 1) // stride_x)
        tiles_y          = 1 + (0 if orig_height <= height else (orig_height - height + stride_y - 1) // stride_y)
        num_tiles        = tiles_x * tiles_y
        if num_tiles > max_tiles:
            raise ValueError(f"vs_tiletools.tile: This would create {num_tiles} tiles per frame (max {max_tiles}). Reduce overlap or increase tile size.")
        assembled_width  = width  + (tiles_x - 1) * stride_x
        assembled_height = height + (tiles_y - 1) * stride_y
        pad_r            = assembled_width  - orig_width
        pad_b            = assembled_height - orig_height
        if pad_r or pad_b:
            clip = _pad_core(clip, right=pad_r, bottom=pad_b, mode=padding, write_props=False)

    # create tiles via cropping in row-major order
    tiles = []
    stride_y_eff = height - overlap_height
    stride_x_eff = width  - overlap_width
    for j in range(tiles_y):
        top = j * stride_y_eff
        for i in range(tiles_x):
            left = i * stride_x_eff
            tiles.append(core.std.CropAbs(clip, width=width, height=height, left=left, top=top))
    out = core.std.Interleave(tiles, modify_duration=False)

    # add frame props for untile
    prop_key = "tiletools_tileprops"
    cfg = dict(
        tile_w    = int(width),
        tile_h    = int(height),
        overlap_w = int(overlap_width),
        overlap_h = int(overlap_height),
        orig_w    = int(orig_width),
        orig_h    = int(orig_height),
        discard   = bool(discard),
    )
    cfg_str = json.dumps(cfg, separators=(",", ":"))
    return core.std.SetFrameProp(out, prop=prop_key, data=[cfg_str])


def untile(clip: vs.VideoNode, fade: bool = False, full_width: int | None = None, full_height: int | None = None, overlap: int | list[int] | None = None) -> vs.VideoNode:
    """Automatically reassembles a clip tiled with `tile()`, even if tiles were since resized.

    Args:
        clip: Tiled clip. Any format.
        fade: If False, crop overlaps. If True, feather/blend across overlaps.
        full_width: Manual mode: Full assembled frame width. `None` means auto-detect.
        full_height: Manual mode: Full assembled frame height. `None` means auto-detect.
        overlap: Manual mode: Overlap between tiles. `None` means auto-detect.
        
            Manual mode is enabled if you provide any of `full_width`, `full_height`, or `overlap`. In manual mode, you must account
            for resized or discarded tiles yourself.  
            Tip: If tiles were discarded, `full_width`/`full_height` are smaller and a multiple of the original tile size.  
            Tip: If tiles were resized 2x, simply double all values.
    """
    
    # check input
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.untile: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.untile: Clip must have constant format and dimensions.")

    # input clip props
    tile_width  = clip.width
    tile_height = clip.height
    clip_format = clip.format
    num_frames  = clip.num_frames
    sub_w       = 1 << (clip_format.subsampling_w or 0)
    sub_h       = 1 << (clip_format.subsampling_h or 0)
    prop_key    = "tiletools_tileprops"
    max_tiles   = 1024

    # decide mode
    manual = any(x is not None for x in (overlap, full_width, full_height))
    if manual and not all(x is not None for x in (overlap, full_width, full_height)):
        raise ValueError("vs_tiletools.untile: In manual mode 'full_width', 'full_height', and 'overlap' are used together. Provide all or none to read them from the frame props.")

    if manual:
        # normalize overlap
        if isinstance(overlap, (tuple, list)):
            if len(overlap) != 2:
                raise ValueError("vs_tiletools.untile: Overlap must be a single value, or a pair [overlap_w, overlap_h].")
            overlap_width, overlap_height = int(overlap[0]), int(overlap[1])
        else:
            overlap_width = overlap_height = int(overlap)
        if overlap_width < 0 or overlap_height < 0:
            raise ValueError("vs_tiletools.untile: Overlap cannot be negative.")
        if overlap_width * 2 > tile_width or overlap_height * 2 > tile_height:
            raise ValueError("vs_tiletools.untile: Overlap can not be larger than half the tile size.")

        orig_width  = int(full_width)
        orig_height = int(full_height)

        # subsampling checks
        _check_modulus(overlap_width, sub_w, "Overlap", "untile", clip_format)
        _check_modulus(overlap_height, sub_h, "Overlap", "untile", clip_format)
        _check_modulus(orig_width, sub_w, "Full_width", "untile", clip_format)
        _check_modulus(orig_height, sub_h, "Full_height", "untile", clip_format)

        # strides
        stride_x = tile_width  - overlap_width
        stride_y = tile_height - overlap_height

        # grid size
        tiles_x = 1 + (0 if orig_width  <= tile_width  else (orig_width  - tile_width  + stride_x - 1) // stride_x)
        tiles_y = 1 + (0 if orig_height <= tile_height else (orig_height - tile_height + stride_y - 1) // stride_y)
        assembled_width  = tile_width  + (tiles_x - 1) * stride_x
        assembled_height = tile_height + (tiles_y - 1) * stride_y
        pad_r = max(0, assembled_width  - orig_width)
        pad_b = max(0, assembled_height - orig_height)

    else:
        # check for tile props
        f0 = clip.get_frame(0)
        if prop_key not in f0.props:
            raise KeyError("vs_tiletools.untile: Clip has no tile props. Did you pass the right clip? Were some frame props deleted? You can also provide them manually.")

        # stored tile props
        raw = f0.props[prop_key]
        cfg = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
        orig_tile_w    = int(cfg["tile_w"])
        orig_tile_h    = int(cfg["tile_h"])
        orig_overlap_w = int(cfg["overlap_w"])
        orig_overlap_h = int(cfg["overlap_h"])
        orig_frame_w   = int(cfg["orig_w"])
        orig_frame_h   = int(cfg["orig_h"])
        discard        = bool(cfg.get("discard", False))

        if orig_overlap_w < 0 or orig_overlap_h < 0:
            raise ValueError("vs_tiletools.untile: Overlap can not be negative.")
        if orig_overlap_w * 2 > orig_tile_w or orig_overlap_h * 2 > orig_tile_h:
            raise ValueError("vs_tiletools.untile: Overlap can not be larger than half the tile size.")

        # compute scales in case the tiles were resized after tiling
        scale_x = tile_width  / orig_tile_w
        scale_y = tile_height / orig_tile_h

        # scale props if needed
        overlap_width  = int(round(orig_overlap_w * scale_x))
        overlap_height = int(round(orig_overlap_h * scale_y))
        orig_width     = int(round(orig_frame_w * scale_x))
        orig_height    = int(round(orig_frame_h * scale_y))

        # make sure all dimensions are divisible by subsampling
        if sub_w > 1:
            orig_width     -= orig_width % sub_w
        if sub_h > 1:
            orig_height    -= orig_height % sub_h
        if sub_w > 1:
            overlap_width  -= overlap_width  % sub_w
        if sub_h > 1:
            overlap_height -= overlap_height % sub_h

        # keep rounded overlaps within half the tile size and aligned to subsampling
        overlap_width  = min(overlap_width,  tile_width  // (2 * sub_w) * sub_w)
        overlap_height = min(overlap_height, tile_height // (2 * sub_h) * sub_h)

        # strides
        stride_x = tile_width  - overlap_width
        stride_y = tile_height - overlap_height

        # derive the grid from the original dimensions so resize rounding cannot change the tile count
        orig_stride_x = orig_tile_w - orig_overlap_w
        orig_stride_y = orig_tile_h - orig_overlap_h
        if discard:
            if orig_frame_w < orig_tile_w or orig_frame_h < orig_tile_h:
                raise ValueError("vs_tiletools.untile: Frame size is smaller than a single tile.")
            tiles_x = 1 + (orig_frame_w - orig_tile_w) // orig_stride_x
            tiles_y = 1 + (orig_frame_h - orig_tile_h) // orig_stride_y
            pad_r   = 0
            pad_b   = 0
        else:
            tiles_x          = 1 + max(0, (orig_frame_w - orig_tile_w + orig_stride_x - 1) // orig_stride_x)
            tiles_y          = 1 + max(0, (orig_frame_h - orig_tile_h + orig_stride_y - 1) // orig_stride_y)
            assembled_width  = tile_width  + (tiles_x - 1) * stride_x
            assembled_height = tile_height + (tiles_y - 1) * stride_y
            pad_r            = max(0, assembled_width  - orig_width)
            pad_b            = max(0, assembled_height - orig_height)

    # deinterleave into tiles
    num_tiles = tiles_x * tiles_y
    if num_tiles > max_tiles:
        raise ValueError(f"vs_tiletools.untile: This would assemble {num_tiles} tiles per frame (max {max_tiles}). Reduce overlap or increase tile size.")
    if num_frames and num_frames % num_tiles != 0:
        raise ValueError(f"vs_tiletools.untile: Clip length ({num_frames} frames) is not divisible by the tiles per frame ({num_tiles} tiles). Was the clip trimmed after tiling?")
    if num_tiles == 1:
        parts = [clip]
    else:
        parts = [core.std.SelectEvery(clip, cycle=num_tiles, offsets=i, modify_duration=False) for i in range(num_tiles)]

    def _crop_tiles(clip, col, row):
        # split and crop overlap
        def _split_overlap(overlap, unit):
            if overlap <= 0:
                return 0, 0
            if unit > 1:
                overlap -= overlap % unit
            h = overlap // 2
            if unit > 1:
                h -= h % unit
            a = h
            b = overlap - a
            return a, b

        half_w_l, half_w_r = _split_overlap(overlap_width,  sub_w)
        half_h_t, half_h_b = _split_overlap(overlap_height, sub_h)

        crop_left   = half_w_l if col > 0 else 0
        crop_right  = half_w_r if col < tiles_x - 1 else 0
        crop_top    = half_h_t if row > 0 else 0
        crop_bottom = half_h_b if row < tiles_y - 1 else 0

        if crop_left or crop_right or crop_top or crop_bottom:
            return core.std.Crop(clip, left=crop_left, right=crop_right, top=crop_top, bottom=crop_bottom)
        return clip

    # mask format and peak 
    mask_format = core.query_video_format(color_family=vs.GRAY, sample_type=clip_format.sample_type, bits_per_sample=clip_format.bits_per_sample, subsampling_w=0, subsampling_h=0)
    mask_peak   = (1.0 if clip_format.sample_type == vs.FLOAT else (1 << clip_format.bits_per_sample) - 1)

    # generate masks for fading
    def _mask_horizontal(h):
        if overlap_width <= 0:
            return None
        black = core.std.BlankClip(clip=clip, format=mask_format.id, width=1, height=1, length=1, color=[0], keep=True)
        white = core.std.BlankClip(clip=clip, format=mask_format.id, width=1, height=1, length=1, color=[mask_peak], keep=True)
        gradient = core.std.StackHorizontal([black, white])
        return core.resize.Bilinear(gradient, width=overlap_width, height=h, src_left=0.5, src_width=1.0, src_top=0.0,  src_height=1.0)

    def _mask_vertical(w):
        if overlap_height <= 0:
            return None
        black = core.std.BlankClip(clip=clip, format=mask_format.id, width=1, height=1, length=1, color=[0], keep=True)
        white = core.std.BlankClip(clip=clip, format=mask_format.id, width=1, height=1, length=1, color=[mask_peak], keep=True)
        gradient = core.std.StackVertical([black, white])
        return core.resize.Bilinear(gradient, width=w, height=overlap_height, src_top=0.5,  src_height=1.0, src_left=0.0, src_width=1.0)

    # share the same gradients across all seams
    horizontal_mask = _mask_horizontal(tile_height) if fade and overlap_width > 0 and tiles_x > 1 else None
    assembled_width = tile_width + (tiles_x - 1) * (tile_width - overlap_width)
    vertical_mask   = _mask_vertical(assembled_width) if fade and overlap_height > 0 and tiles_y > 1 else None

    # do fading
    def _fade_horizontal(left, right):
        # fade two tiles horizontally
        if overlap_width <= 0:
            return [left, right]
        keep_left      = core.std.Crop(left,  right=overlap_width) if left.width > overlap_width else None
        keep_right     = core.std.Crop(right, left=overlap_width)
        overlap_left   = core.std.Crop(left,  left=left.width - overlap_width)
        overlap_right  = core.std.Crop(right, right=right.width - overlap_width)
        overlap        = _maskedmerge(overlap_left, overlap_right, horizontal_mask)
        return [keep_left, overlap, keep_right] if keep_left is not None else [overlap, keep_right]

    def _fade_vertical(top, bottom):
        # fade two rows vertically
        if overlap_height <= 0:
            return [top, bottom]
        keep_top       = core.std.Crop(top,    bottom=overlap_height) if top.height > overlap_height else None
        keep_bottom    = core.std.Crop(bottom, top=overlap_height)
        overlap_top    = core.std.Crop(top,    top=top.height - overlap_height)
        overlap_bottom = core.std.Crop(bottom, bottom=bottom.height - overlap_height)
        overlap        = _maskedmerge(overlap_top, overlap_bottom, vertical_mask)
        return [keep_top, overlap, keep_bottom] if keep_top is not None else [overlap, keep_bottom]

    if not fade:
        # crop half overlaps and stack
        rows = []
        for j in range(tiles_y):
            row_tiles = [_crop_tiles(parts[j * tiles_x + i], i, j) for i in range(tiles_x)]
            row = row_tiles[0] if tiles_x == 1 else core.std.StackHorizontal(row_tiles)
            rows.append(row)
        full = rows[0] if tiles_y == 1 else core.std.StackVertical(rows)
    else:
        # fade horizontally across each row
        rows = []
        for j in range(tiles_y):
            row_parts = [parts[j * tiles_x + 0]]
            for i in range(1, tiles_x):
                row_parts.extend(_fade_horizontal(row_parts.pop(), parts[j * tiles_x + i]))
            row = row_parts[0] if len(row_parts) == 1 else core.std.StackHorizontal(row_parts)
            rows.append(row)
        # fade vertically across the rows
        full_parts = [rows[0]]
        for j in range(1, tiles_y):
            full_parts.extend(_fade_vertical(full_parts.pop(), rows[j]))
        full = full_parts[0] if len(full_parts) == 1 else core.std.StackVertical(full_parts)

    # remove padding if needed
    if pad_r or pad_b:
        full = core.std.Crop(full, right=pad_r, bottom=pad_b)

    return core.std.RemoveFrameProps(full, props=[prop_key])


def extend(clip: vs.VideoNode, start: int = 0, end: int = 0, length: int | None = None, mode: str | float | list[float] = "mirror") -> vs.VideoNode:
    """Extends (temporally pads) a clip using various padding modes.

    Args:
        clip: Clip to pad. Any format.
        start: Number of frames to add at the start. Mutually exclusive with `length`.
        end: Number of frames to add at the end. Mutually exclusive with `length`.
        length: Pads clip to this absolute number of frames. Mutually exclusive with `start`/`end`.
        mode: `mirror`, `loop`, `repeat`, `black`, or a custom color in 8-bit scale like `[128, 128, 128]`.
    """
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.extend: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.extend: Clip must have constant format and dimensions.")

    # extend
    return _extend_core(clip=clip, start=start, end=end, length=length, mode=mode, write_props=True)


def trim(clip: vs.VideoNode, start: int | None = None, end: int | None = None, length: int | None = None) -> vs.VideoNode:
    """Automatically trims temporal padding added by `extend()`.
    
    Args:
        clip: Temporally padded clip. Any format.
        start: Manual mode: Number of frames to remove at the start. `None` means auto-detect.
        end: Manual mode: Number of frames to remove at the end. Mutually exclusive with `length`. `None` means auto-detect.
        length: Manual mode: Trim to exactly this many frames, starting at `start`. Mutually exclusive with `end`. `None` means auto-detect.
        
            Manual mode is enabled if you provide any of `start`, `end`, or `length`.
    """
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.trim: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.trim: Clip must have constant format and dimensions.")

    prop_key = "tiletools_extendprops"
    manual   = any(v is not None for v in (start, end, length))
    
    # manual trim
    if manual:
        if length is not None and end is not None:
            raise ValueError("vs_tiletools.trim: Use either start/end or start/length, not all three.")
        
        if length is not None:
            start_pad = 0 if start is None else int(start)
            length    = int(length)

            if start_pad < 0:
                raise ValueError("vs_tiletools.trim: Start can not be negative.")
            if length < 1:
                raise ValueError("vs_tiletools.trim: Length must be at least 1.")
            if start_pad >= clip.num_frames:
                raise ValueError("vs_tiletools.trim: Start can not be larger than clip length.")
            if length > clip.num_frames - start_pad:
                raise ValueError("vs_tiletools.trim: Length can not extend past clip end.")

            end_pad = clip.num_frames - (start_pad + length)
        else:
            start_pad = 0 if start is None else int(start)
            end_pad   = 0 if end   is None else int(end)

    # auto trim
    else:
        f0 = clip.get_frame(0)
        if prop_key not in f0.props:
            raise KeyError("vs_tiletools.trim: Clip has no temporal pad props. Did you pass the right clip? Were frame props deleted? You can also trim manually.")

        raw       = f0.props[prop_key]
        cfg       = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
        start_pad = int(cfg.get("start_pad", 0))
        end_pad   = int(cfg.get("end_pad", 0))

    # if nothing to trim, just remove props and return
    if start_pad == 0 and end_pad == 0:
        return core.std.RemoveFrameProps(clip, props=[prop_key])

    if start_pad < 0 or end_pad < 0:
        raise ValueError("vs_tiletools.trim: Start or end can not be negative.")
    if start_pad + end_pad >= clip.num_frames:
        raise ValueError("vs_tiletools.trim: Trim can not be larger than clip length.")

    # trim and remove frame props
    out = clip[start_pad: clip.num_frames - end_pad] if end_pad else clip[start_pad:]
    return core.std.RemoveFrameProps(out, props=[prop_key])


def crossfade(clipa: vs.VideoNode, clipb: vs.VideoNode, length: int = 10) -> vs.VideoNode:
    """Crossfades between two clips without FrameEval/ModifyFrame.

    Args:
        clipa: First clip to crossfade from. Any format, as long as it matches clipb.
        clipb: Second clip to crossfade to. Any format, as long as it matches clipa.
        length: Length of the crossfade. For example, 10 will fade the last 10 frames of `clipa`
            into the first 10 frames of `clipb`.
    """
    
    # checks
    if not isinstance(clipa, vs.VideoNode):
        raise TypeError("vs_tiletools.crossfade: First input clip must be a vapoursynth clip.")
    if not isinstance(clipb, vs.VideoNode):
        raise TypeError("vs_tiletools.crossfade: Second input clip must be a vapoursynth clip.")
    if clipa.format.id == vs.PresetVideoFormat.NONE or clipa.width == 0 or clipa.height == 0:
        raise TypeError("vs_tiletools.crossfade: First input clip must have constant format and dimensions.")
    if clipb.format.id == vs.PresetVideoFormat.NONE or clipb.width == 0 or clipb.height == 0:
        raise TypeError("vs_tiletools.crossfade: Second input clip must have constant format and dimensions.")
    if clipa.format.id != clipb.format.id or clipa.width != clipb.width or clipa.height != clipb.height:
        raise ValueError("vs_tiletools.crossfade: Both clips must have the same format and dimensions.")
    if length > min(clipa.num_frames, clipb.num_frames):
        raise ValueError("vs_tiletools.crossfade: Length can not be larger than the shorter clip.")
    if length <= 0:
        return core.std.Splice([clipa, clipb])

    a_tail = clipa[-length:]
    b_head = clipb[:length]

    # calculate weights before multiplying pixels to avoid overflow on large float values
    fade = _advanced_expr([a_tail, b_head], f"N 1 + {length + 1} / w! x 1 w@ - * y w@ * +")

    # reassemble
    parts = []
    if clipa.num_frames > length:
        parts.append(clipa[:-length])
    parts.append(fade)
    if clipb.num_frames > length:
        parts.append(clipb[length:])
    return core.std.Splice(parts)


def insert_overlaps(clip: vs.VideoNode, length: int = 20, overlap: int = 5, padding: str | float | list[float] | None = "mirror") -> vs.VideoNode:
    """Inserts temporal overlaps at the end of fixed length chunks/temporal windows into the clip. That means a chunk with 
    `length=20` and `overlap=5` will produce a clip with this frame pattern: `0–19`, `15–34`, `30–49`, and so on.
    In combination with the `trim_overlaps()` function, the inserted overlaps can then be used to crossfade between chunks and
    eliminate sudden jumps/seams that can occur on chunk/window based functions like https://github.com/pifroggi/vs_undistort.

    Args:
        clip: Clip that should get overlaps inserted. Any format.
        length: Chunk/temporal window length.
        overlap: Overlap from one chunk to the next. When overlap is increased, the chunk length is not
            altered, that means the total amount of chunks per clip increases.
        padding: How to handle the last chunk of the clip if it is smaller than length. It can be padded with modes `mirror`,
            `repeat`, `loop`, `black`, a custom color in 8-bit scale `[128, 128, 128]`, discarded with `discard`, or left as is with `None`.
    """
    
    # checks
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.insert_overlaps: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.insert_overlaps: Clip must have constant format and dimensions.")
    if length < 1:
        raise ValueError("vs_tiletools.insert_overlaps: Chunk/temporal window length must be at least 1.")
    if clip.num_frames < length:
        raise ValueError("vs_tiletools.insert_overlaps: Chunk/temporal window length must be shorter than clip length.")
    if overlap < 0 or overlap * 2 > length:
        raise ValueError("vs_tiletools.insert_overlaps: Overlap can not be negative or larger than half the window length.")

    num_frames  = clip.num_frames
    stride      = length - overlap

    # assemble complete windows with a repeating overlap prefix
    full_windows = (num_frames - length) // stride + 1
    if overlap and full_windows > 1:
        # two strides also cover a one-frame stride, selectevery needs cycle of at least two
        offsets  = list(range(overlap)) + list(range(stride))
        offsets += [offset + stride for offset in offsets]
        repeated = core.std.SelectEvery(clip, cycle=2 * stride, offsets=offsets, modify_duration=False)
        complete = core.std.Trim(repeated, first=overlap, length=full_windows * length)
    else:
        complete = clip[:full_windows * length]

    # padding for the remaining short window
    window_list = [complete]
    start_frame = full_windows * stride
    while start_frame < num_frames:
        end_frame   = min(num_frames - 1, start_frame + length - 1)
        window_clip = core.std.Trim(clip, first=start_frame, last=end_frame)

        frames_present = end_frame - start_frame + 1
        frames_missing = length - frames_present

        if frames_missing > 0:
            pad_mode = padding

            # drop final short window
            if pad_mode == "discard":
                break

            # leave shorter as is
            elif pad_mode is None or (isinstance(pad_mode, str) and pad_mode == "none"):
                padded_window = window_clip  

            # pad with extend
            elif (isinstance(pad_mode, str) and pad_mode in {"mirror", "loop", "repeat", "black"}) or isinstance(pad_mode, (Real, list, tuple)):
                padded_window = _extend_core(window_clip, length=length, mode=pad_mode, write_props=False)

            else:
                raise ValueError("vs_tiletools.insert_overlaps: Padding must be 'mirror', 'loop', 'repeat', 'black', or a custom color like [128, 128, 128].")
        
        else:
            padded_window = window_clip

        window_list.append(padded_window)
        start_frame += stride

    out = core.std.Splice(window_list)

    # window props
    if isinstance(padding, (list, tuple)):
        pad_tag = "color"
    elif padding is None:
        pad_tag = "none"
    elif isinstance(padding, str):
        pad_tag = padding
    else:
        pad_tag = "none"

    prop_key = "tiletools_overlapprops"
    cfg = dict(
        orig_length=int(num_frames),
        window_length=int(length),
        overlap=int(overlap),
        padding=pad_tag,
    )
    cfg_str = json.dumps(cfg, separators=(",", ":"))
    return core.std.SetFrameProp(out, prop=prop_key, data=[cfg_str])


def trim_overlaps(clip: vs.VideoNode, fade: bool = False, full_length: int | None = None, window_length: int | None = None, overlap: int | None = None) -> vs.VideoNode:
    """Automatically removes the overlaps iserted by `insert_overlaps()` and optionally uses them to crossfade between chunks/windows.

    Args:
        clip: Clip with inserted overlaps. Any format.
        fade: If False, trim overlaps. If True, crossfade across overlaps.
        full_length: Manual mode: Full clip length without overlaps. `None` means auto-detect.
        window_length: Manual mode: Length of one chunk/temporal window. `None` means auto-detect.
        overlap: Manual mode: Overlap between chunks/temporal windows. `None` means auto-detect.
        
            Manual mode is enabled if you provide any of `full_length`, `window_length`, or `overlap`. In manual mode you have
            to account for a discarded window yourself.  
            Tip: If the last chunk/window was discarded, the `full_length` is now smaller and a multiple of `window_length`.  
            Tip: If the clip was interpolated to 2x after inserting overlaps, simply double all values.
    """
    
    # checks
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.trim_overlaps: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.trim_overlaps: Clip must have constant format and dimensions.")

    # decide mode
    prop_key = "tiletools_overlapprops"
    manual   = any(x is not None for x in (full_length, window_length, overlap))
    if manual and not all(x is not None for x in (full_length, window_length, overlap)):
        raise ValueError("vs_tiletools.trim_overlaps: In manual mode 'full_length', 'window_length', and 'overlap' are used together. Provide all or none to read them from the frame props.")

    if manual:
        original_length = int(full_length)
        window_length   = int(window_length)
        overlap         = int(overlap)

    else:
        # get stored window props
        f0 = clip.get_frame(0)
        if prop_key not in f0.props:
            raise KeyError("vs_tiletools.trim_overlaps: Clip has no overlap props. Did you pass the right clip? Were some frame props deleted? You can also provide them manually.")

        # stored window props
        raw = f0.props[prop_key]
        cfg = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
        original_length = int(cfg["orig_length"])
        window_length   = int(cfg["window_length"])
        overlap         = int(cfg["overlap"])

    if window_length < 1:
        raise ValueError("vs_tiletools.trim_overlaps: Window length must be at least 1.")
    if overlap < 0 or overlap * 2 > window_length:
        raise ValueError("vs_tiletools.trim_overlaps: Overlap can not be negative or larger than half the window length.")

    num_frames = clip.num_frames

    # keep the first window, then skip the overlap in every following window
    if not fade or overlap == 0:
        reassembled = clip
        if overlap and num_frames > window_length:
            reassembled = clip[:window_length]
            if num_frames > window_length + overlap:
                rest = core.std.SelectEvery(clip[window_length:], cycle=window_length, offsets=list(range(overlap, window_length)), modify_duration=False)
                reassembled = core.std.Splice([reassembled, rest])

    # blend independent seams and splice once
    else:
        # split the concatenated clip back into windows
        num_windows = (num_frames + window_length - 1) // window_length
        window_list: list[vs.VideoNode] = []
        for i in range(num_windows):
            start = i * window_length
            end   = min((i + 1) * window_length, num_frames)
            window_list.append(clip[start:end])

        pieces = [window_list[0]]
        for next_window in window_list[1:]:
            previous_window  = pieces.pop()
            crossfade_length = min(overlap, previous_window.num_frames, next_window.num_frames)
            if previous_window.num_frames > crossfade_length:
                pieces.append(previous_window[:-crossfade_length])
            pieces.append(crossfade(previous_window[-crossfade_length:], next_window[:crossfade_length], crossfade_length))
            if next_window.num_frames > crossfade_length:
                pieces.append(next_window[crossfade_length:])
        reassembled = pieces[0] if len(pieces) == 1 else core.std.Splice(pieces)

    # trim to original length
    final_length = min(original_length, reassembled.num_frames)
    out = reassembled[:final_length]
    return core.std.RemoveFrameProps(out, props=[prop_key])


def markdups(clip: vs.VideoNode, thresh: float = 0.3) -> vs.VideoNode:
    """Marks up to 5 consecutive frames as duplicates if they are near identical, which can later be skipped using `skipdups()`. 

    Args:
        clip: Clip were duplicates should be marked. Any format.
        thresh: Similarity threshold. If the difference between two consecutive frames is lower than this value, the
            frame is marked as a duplicate. If the value is 0, only 100% identical frames will be marked as duplicate.
            Keep it a little above 0 due to noise and compression. The default worked nicely for me on anime.
    """
    
    # checks
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.markdups: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.markdups: Clip must have constant format and dimensions.")
    thresh = float(thresh)
    if thresh < 0.0:
        raise ValueError("vs_tiletools.markdups: Threshold can not be negative.")

    global markdup_id
    thresh   = thresh * 10  # make input tresh values a little smaller
    max_back = 5
    markprop = "tiletools_markprops"
    idprop   = "tiletools_propsrcid"
    diffprop = "_BUTTERAUGLI_INFNorm"
    
    measure = core.resize.Bicubic(clip, width=720, height=480) if (clip.width > 720 or clip.height > 480) else clip  # resize to lower res for faster diffs
    measure = core.vship.BUTTERAUGLI(_backshift(measure, 1)[1], measure, numStream=4, intensity_multiplier=203)      # diff between current frame and previous, vship autoconverts format now
    clip    = core.std.CopyFrameProps(clip, measure, diffprop)           # copy just the needed prop to the original clip
    shifts  = _backshift(clip, max_back - 1)                             # [diff(n), diff(n-1), ..., diff(n-4)]

    expr = "0"
    for i in reversed(range(max_back)):
        expr = f"N {i} > src{i}.{diffprop} {thresh} < * 1 {expr} + 0 ?"  # always choose earliest dup under thresh within max_back

    marked  = core.akarin.PropExpr(shifts, lambda: {markprop: expr})     # mark frames with expr
    this_id = markdup_id
    markdup_id += 1                                                      # increment id for prop clip
    marked  = core.std.SetFrameProp(marked, prop=idprop, intval=this_id) # set id prop so skipdups can find the prop_src clip from the registry
    markdup_reg[this_id] = marked                                        # add to registry for auto detection in skipdups
    return marked


def skipdups(clip: vs.VideoNode, prop_src: vs.VideoNode | None = None, debug: bool = False) -> vs.VideoNode:
    """Skips processing of up to 5 consecutive duplicate frames marked by `markdups()`. That means the marked frames will copy
    one of the previous 5 frames instead of submitting the current frame for processing. This speeds up heavy filters
    sandwiched inbetween `markdups()` and `skipdups()`.
       
    Keep in mind that if you use a heavy spatial filter, followed by a temporal filter, both inside of the sandwich, the
    speedup will be negated, because the temporal filter will request the marked frames anyway. For this reason, it is
    recommended to use temporal filters outside the sandwich.

    Args:
        clip: Clip with marked duplicates. Any format.
        prop_src: Optional prop source clip. This should be auto-detected. But if the frame props of the first clip
            got lost, you can set it here manually. It should be the clip directly returned by `markdups()`.
        debug: Overlays the frame number of the selected frame and the difference value to the previous frame onto the output.
            This is useful to finetune the sensitivity threshold in `markdups()`.
    """
    
    # checks
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_tiletools.skipdups: Clip must be a vapoursynth clip.")
    if clip.format.id == vs.PresetVideoFormat.NONE or clip.width == 0 or clip.height == 0:
        raise TypeError("vs_tiletools.skipdups: Clip must have constant format and dimensions.")

    max_back = 5
    markprop = "tiletools_markprops"
    idprop   = "tiletools_propsrcid"
    diffprop = "_BUTTERAUGLI_INFNorm"

    if prop_src is None:
        # get id for prop source clip from first frame
        f0 = clip.get_frame(0)
        if idprop not in f0.props:
            raise KeyError("vs_tiletools.skipdups: Clip is missing required props. Did you pass the right clip? Were frame props deleted? Make sure to use markdups first.")
        this_id  = int(f0.props[idprop])
        prop_src = markdup_reg.get(this_id)

    if not isinstance(prop_src, vs.VideoNode):
        raise TypeError("vs_tiletools.skipdups: Prop source must be a vapoursynth clip.")
    if prop_src.format.id == vs.PresetVideoFormat.NONE or prop_src.width == 0 or prop_src.height == 0:
        raise TypeError("vs_tiletools.skipdups: Prop source must have constant format and dimensions.")
    if clip.num_frames != prop_src.num_frames:
        raise ValueError("vs_tiletools.skipdups: Frame count changed between markdups and skipdups. This is not supported.")

    if debug:
        clip_format = clip.format
        if clip_format.sample_type == vs.FLOAT and clip_format.bits_per_sample == 16:      # convert to fp32 if input is fp16 for text overlay
            clip = core.resize.Point(clip, format=clip.format.replace(bits_per_sample=32))
        text = lambda n, c=clip: c.text.Text(f"\n\nChosen replacement frame: {n}", alignment=9, scale=2)
        clip = core.std.FrameEval(clip, text)                                              # print current frame, will stand still after select if skipped
    
    choices = _backshift(clip, max_back)                                                   # choices are clip shifted back by 0-max_back
    expr = f"x.{markprop} {max_back} < x.{markprop} N {max_back} % x.{markprop} min ?"     # if markprop < max_back: skip as much as possible, else (long run) throttle shift so it doesn't slide forever
    out  = core.akarin.Select(choices, [prop_src], [expr])                                 # each frame selects the clip with an earlier frame if possible
    out  = core.std.CopyFrameProps(out, prop_src, props=["_DurationNum", "_DurationDen"])  # copy original correctly ordered fps props 
    
    if debug:
        text = lambda n, f, c=out: c.text.Text(f"Difference to previous frame: {f.props[diffprop] / 10:.2f}\nCurrent frame: {n}", alignment=9, scale=2)
        out  = core.std.FrameEval(out, text, prop_src=[prop_src])                          # round prop to 2 decimal places, divide by 10, render debug overlay
        if clip_format.sample_type == vs.FLOAT and clip_format.bits_per_sample == 16:
            out = core.resize.Point(out, format=clip.format.replace(bits_per_sample=16))
    
    return core.std.RemoveFrameProps(out, props=[markprop, idprop, diffprop])
