//! Aligned `f32` storage: weights and activations that vector code reads and writes.

use std::alloc::{alloc_zeroed, dealloc, handle_alloc_error, Layout};
use std::ops::{Deref, DerefMut};

/// Large buffers are aligned to a huge page, so the kernel can back them with 2 MB pages.
const HUGE: usize = 2 << 20;
/// Alignment of small ones: a cache line.
const LINE: usize = 64;

/// A zeroed, fixed-size, aligned buffer of `f32`.
pub struct Buf {
    ptr: *mut f32,
    len: usize,
}

// SAFETY: `Buf` owns its memory and hands out references only through `&self` and `&mut self`,
// as `Box<[f32]>` does.
unsafe impl Send for Buf {}
// SAFETY: as above; shared access is read only.
unsafe impl Sync for Buf {}

fn layout(len: usize) -> Layout {
    let bytes = len * size_of::<f32>();
    let align = if bytes >= HUGE { HUGE } else { LINE };
    match Layout::from_size_align(bytes.next_multiple_of(align), align) {
        Ok(layout) => layout,
        Err(_) => handle_alloc_error(Layout::new::<f32>()),
    }
}

impl Buf {
    /// `len` zeros.
    pub fn new(len: usize) -> Self {
        if len == 0 {
            return Self {
                ptr: std::ptr::NonNull::<Line>::dangling().as_ptr().cast(),
                len,
            };
        }
        let layout = layout(len);
        // SAFETY: the size is not zero.
        let ptr = unsafe { alloc_zeroed(layout) };
        if ptr.is_null() {
            handle_alloc_error(layout);
        }
        if layout.align() == HUGE {
            // SAFETY: the range is this allocation; the advice changes no contents, and it is
            // fine for the kernel to ignore it.
            unsafe { libc::madvise(ptr.cast(), layout.size(), libc::MADV_HUGEPAGE) };
        }
        Self {
            ptr: ptr.cast(),
            len,
        }
    }

    /// At least `len` elements; the contents are kept only when it was already long enough.
    pub fn grow(&mut self, len: usize) {
        if self.len < len {
            *self = Self::new(len + len / 8);
        }
    }

    /// Free a buffer of more than `len` elements, so that one unusually large piece of work does
    /// not hold its memory for good.
    pub fn release_beyond(&mut self, len: usize) {
        if self.len > len {
            *self = Self::default();
        }
    }
}

/// Four floats as half-precision numbers, for data another processor reads.
///
/// # Safety
/// Needs F16C, and `to` must be valid for eight bytes.
#[inline]
#[target_feature(enable = "f16c")]
pub unsafe fn store_half4(from: &[f32; 4], to: *mut u8) {
    use std::arch::x86_64::{
        _mm_cvtps_ph, _mm_loadu_ps, _mm_storel_epi64, _MM_FROUND_TO_NEAREST_INT,
    };
    // SAFETY: reads the four floats and writes the eight bytes the caller vouches for.
    unsafe {
        let half = _mm_cvtps_ph::<_MM_FROUND_TO_NEAREST_INT>(_mm_loadu_ps(from.as_ptr()));
        _mm_storel_epi64(to.cast(), half);
    }
}

/// Return memory that was freed to the system. Loading a model reads and converts hundreds of
/// megabytes in pieces, which the allocator would otherwise keep for later.
pub fn release_free_memory() {
    #[cfg(target_env = "gnu")]
    // SAFETY: only affects memory nothing uses.
    unsafe {
        libc::malloc_trim(0);
    }
}

/// Only for the alignment of an empty buffer's pointer.
#[repr(align(64))]
struct Line;

impl Default for Buf {
    fn default() -> Self {
        Self::new(0)
    }
}

impl From<&[f32]> for Buf {
    fn from(from: &[f32]) -> Self {
        let mut buf = Self::new(from.len());
        buf.copy_from_slice(from);
        buf
    }
}

impl Drop for Buf {
    fn drop(&mut self) {
        if self.len > 0 {
            // SAFETY: allocated in `new` with the same layout, which depends on `len` alone.
            unsafe { dealloc(self.ptr.cast(), layout(self.len)) };
        }
    }
}

impl Deref for Buf {
    type Target = [f32];
    fn deref(&self) -> &[f32] {
        // SAFETY: `ptr` is valid for `len` initialised (zeroed) elements while `self` lives.
        unsafe { std::slice::from_raw_parts(self.ptr, self.len) }
    }
}

impl DerefMut for Buf {
    fn deref_mut(&mut self) -> &mut [f32] {
        // SAFETY: as in `deref`, and `&mut self` makes the access unique.
        unsafe { std::slice::from_raw_parts_mut(self.ptr, self.len) }
    }
}

/// A raw pointer that tasks of one region share. The code that makes one is responsible for
/// the tasks writing disjoint parts.
#[derive(Clone, Copy)]
pub struct Shared<T>(*mut T);

// SAFETY: sharing the pointer is harmless; every use of it is an unsafe block whose comment
// says why the parts are disjoint.
unsafe impl<T: Send> Send for Shared<T> {}
// SAFETY: as above.
unsafe impl<T: Send> Sync for Shared<T> {}

impl<T> Shared<T> {
    pub fn new(slice: &mut [T]) -> Self {
        Self(slice.as_mut_ptr())
    }

    pub fn get(&self) -> *mut T {
        self.0
    }
}

#[cfg(test)]
mod tests {
    use super::Buf;

    #[test]
    fn buffers_are_zeroed_aligned_and_writable() {
        for len in [0, 1, 7, 16, 1000, 600_000] {
            let mut b = Buf::new(len);
            assert_eq!(b.len(), len);
            assert!(b.iter().all(|&x| x == 0.0));
            assert_eq!(b.as_ptr() as usize % 64, 0);
            b.fill(1.5);
            assert_eq!(b.iter().sum::<f32>(), 1.5 * len as f32);
        }
    }

    #[test]
    fn grow_keeps_a_long_enough_buffer() {
        let mut b = Buf::from(&[1.0, 2.0, 3.0][..]);
        b.grow(2);
        assert_eq!(&b[..], &[1.0, 2.0, 3.0]);
        b.grow(10);
        assert!(b.len() >= 10);
        let len = b.len();
        b.release_beyond(len);
        assert_eq!(b.len(), len);
        b.release_beyond(len - 1);
        assert!(b.is_empty());
    }
}
