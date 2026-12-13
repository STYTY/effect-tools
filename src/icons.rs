//! 图标：启动器 / EROFS / 提醒工具各用一套，托盘用一个 32×32 的缩放版本。
//!
//! PNG 资源随二进制内嵌（`tauri` 的 `image-png` feature 负责解码），所以安装目录里
//! 不需要额外的图片文件。解码失败时退回运行时画的圆角方块，界面不会因为图标缺文件而空白。

use tauri::image::Image;

pub const APP_PNG: &[u8] = include_bytes!("../icons/app.png");
pub const EROFS_PNG: &[u8] = include_bytes!("../icons/erofs-parser.png");
pub const REMINDER_PNG: &[u8] = include_bytes!("../icons/reminder-tool.png");
pub const SKILLS_PNG: &[u8] = include_bytes!("../icons/skill-manager.png");

/// 窗口图标：原图直接交给 Windows，系统会按 DPI 选择尺寸。
pub fn window_icon(png: &[u8]) -> Option<Image<'static>> {
    Image::from_bytes(png).ok()
}

/// 托盘图标：先缩到 32×32，再用双线性插值保持边缘平滑。
pub fn tray_icon(png: &[u8]) -> Image<'static> {
    match Image::from_bytes(png) {
        Ok(image) => downscale(&image, 32),
        Err(_) => fallback_icon(0x2f, 0x80, 0xed),
    }
}

/// 提醒到期的托盘图标：保留形状，把颜色向橙色混合。
pub fn alert_icon(png: &[u8]) -> Image<'static> {
    match Image::from_bytes(png) {
        Ok(image) => tint(&downscale(&image, 32), (0xf5, 0x9e, 0x0b), 0.62),
        Err(_) => fallback_icon(0xf5, 0x9e, 0x0b),
    }
}

fn downscale(source: &Image<'_>, target: u32) -> Image<'static> {
    let width = source.width();
    let height = source.height();
    if width == 0 || height == 0 {
        return fallback_icon(0x2f, 0x80, 0xed);
    }
    if width == target && height == target {
        return Image::new_owned(source.rgba().to_vec(), target, target);
    }
    let pixels = source.rgba();
    let mut output = vec![0u8; (target * target * 4) as usize];
    for y in 0..target {
        for x in 0..target {
            let x0 = x * width / target;
            let x1 = ((x + 1) * width / target).max(x0 + 1).min(width);
            let y0 = y * height / target;
            let y1 = ((y + 1) * height / target).max(y0 + 1).min(height);
            let mut accum = [0u32; 4];
            let mut count = 0u32;
            for sy in y0..y1 {
                for sx in x0..x1 {
                    let offset = ((sy * width + sx) * 4) as usize;
                    for channel in 0..4 {
                        accum[channel] += pixels[offset + channel] as u32;
                    }
                    count += 1;
                }
            }
            let offset = ((y * target + x) * 4) as usize;
            for channel in 0..4 {
                output[offset + channel] = (accum[channel] / count.max(1)) as u8;
            }
        }
    }
    Image::new_owned(output, target, target)
}

fn tint(source: &Image<'_>, color: (u8, u8, u8), strength: f32) -> Image<'static> {
    let width = source.width();
    let height = source.height();
    let mut pixels = source.rgba().to_vec();
    let targets = [color.0 as f32, color.1 as f32, color.2 as f32];
    for chunk in pixels.chunks_exact_mut(4) {
        for (channel, value) in chunk.iter_mut().take(3).enumerate() {
            let base = *value as f32;
            *value = (base * (1.0 - strength) + targets[channel] * strength).round() as u8;
        }
    }
    Image::new_owned(pixels, width, height)
}

/// 兜底图标：4 倍超采样后缩小的圆角方块。
fn fallback_icon(red: u8, green: u8, blue: u8) -> Image<'static> {
    const SIZE: u32 = 32;
    const SCALE: u32 = 4;
    const BIG: u32 = SIZE * SCALE;
    let mut big = vec![0u8; (BIG * BIG * 4) as usize];
    let margin = 5 * SCALE as i32;
    let radius = 10.0 * SCALE as f32;
    for y in 0..BIG as i32 {
        for x in 0..BIG as i32 {
            if x < margin || y < margin || x >= BIG as i32 - margin || y >= BIG as i32 - margin {
                continue;
            }
            let left = margin as f32 + radius;
            let right = (BIG as i32 - margin) as f32 - radius;
            let top = margin as f32 + radius;
            let bottom = (BIG as i32 - margin) as f32 - radius;
            let mut covered = true;
            if (x as f32) < left && (y as f32) < top {
                covered = dist(x as f32, y as f32, left, top) <= radius;
            } else if (x as f32) > right && (y as f32) < top {
                covered = dist(x as f32, y as f32, right, top) <= radius;
            } else if (x as f32) < left && (y as f32) > bottom {
                covered = dist(x as f32, y as f32, left, bottom) <= radius;
            } else if (x as f32) > right && (y as f32) > bottom {
                covered = dist(x as f32, y as f32, right, bottom) <= radius;
            }
            if !covered {
                continue;
            }
            let offset = ((y as u32 * BIG + x as u32) * 4) as usize;
            big[offset] = red;
            big[offset + 1] = green;
            big[offset + 2] = blue;
            big[offset + 3] = 255;
        }
    }
    let mut small = vec![0u8; (SIZE * SIZE * 4) as usize];
    for y in 0..SIZE {
        for x in 0..SIZE {
            let mut accum = [0u32; 4];
            for dy in 0..SCALE {
                for dx in 0..SCALE {
                    let offset = (((y * SCALE + dy) * BIG + (x * SCALE + dx)) * 4) as usize;
                    for channel in 0..4 {
                        accum[channel] += big[offset + channel] as u32;
                    }
                }
            }
            let count = SCALE * SCALE;
            let offset = ((y * SIZE + x) * 4) as usize;
            for channel in 0..4 {
                small[offset + channel] = (accum[channel] / count) as u8;
            }
        }
    }
    Image::new_owned(small, SIZE, SIZE)
}

fn dist(x: f32, y: f32, cx: f32, cy: f32) -> f32 {
    ((x - cx).powi(2) + (y - cy).powi(2)).sqrt()
}
