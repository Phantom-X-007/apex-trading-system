//! Minimal, zero-dependency Node-API v8 C-ABI layer with runtime symbol resolution.
//!
//! All `unsafe` FFI code in `apex-napi` is confined to this module; kernel marshaling in
//! `kernels.rs` is compiled under `#[forbid(unsafe_code)]`.
//!
//! On Windows, `node.exe` exports all `napi_*` C functions from the host process module
//! (`GetModuleHandleA(NULL)` + `GetProcAddress`), so `cargo build --release` links cleanly
//! without needing `node.lib`, `node-gyp`, or network downloads. On Unix, symbols resolve via
//! `dlsym(RTLD_DEFAULT, ...)`.

use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::ptr;
use std::sync::OnceLock;

pub type NapiEnv = *mut c_void;
pub type NapiValue = *mut c_void;
pub type NapiCallbackInfo = *mut c_void;
pub type NapiStatus = c_int;
pub type NapiValuetype = c_int;
pub type NapiCallback = unsafe extern "C" fn(NapiEnv, NapiCallbackInfo) -> NapiValue;

pub const NAPI_OK: NapiStatus = 0;
pub const NAPI_PENDING_EXCEPTION: NapiStatus = 10;

pub const NAPI_UNDEFINED: NapiValuetype = 0;
pub const NAPI_NULL: NapiValuetype = 1;
pub const NAPI_BOOLEAN: NapiValuetype = 2;
pub const NAPI_NUMBER: NapiValuetype = 3;
pub const NAPI_STRING: NapiValuetype = 4;
pub const NAPI_OBJECT: NapiValuetype = 6;
pub const NAPI_BIGINT: NapiValuetype = 9;

const NAPI_AUTO_LENGTH: usize = usize::MAX;
const MAX_INT_STRING_BYTES: usize = 64;
const STACK_STR_CAP: usize = 128;
/// With a 128-byte buffer (127 bytes + NUL), UTF-8 truncation can leave at most 3 trailing bytes
/// unused (max 4-byte UTF-8 codepoint), so any returned byte count < 124 is guaranteed complete.
const STACK_STR_COMPLETE_LIMIT: usize = STACK_STR_CAP - 4;

/// Opaque handle to a JS value inside the current N-API handle scope.
#[derive(Clone, Copy)]
pub struct JsVal(NapiValue);

/// Opaque handle to the current Node-API callback invocation arguments.
#[derive(Clone, Copy)]
pub struct CbInfo(NapiCallbackInfo);

/// Typed error mapped to the matching JS Error constructor on return to Node.js.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NapiErr {
    Type(String),
    Range(String),
    Error(String),
    PendingException,
}

impl NapiErr {
    pub fn type_err(msg: impl Into<String>) -> Self {
        Self::Type(msg.into())
    }

    pub fn range_err(msg: impl Into<String>) -> Self {
        Self::Range(msg.into())
    }

    pub fn error(msg: impl Into<String>) -> Self {
        Self::Error(msg.into())
    }
}

pub type NapiResult<T> = Result<T, NapiErr>;

type FnCreateFunction =
    unsafe extern "C" fn(NapiEnv, *const c_char, usize, NapiCallback, *mut c_void, *mut NapiValue) -> NapiStatus;
type FnSetNamedProperty = unsafe extern "C" fn(NapiEnv, NapiValue, *const c_char, NapiValue) -> NapiStatus;
type FnGetNamedProperty = unsafe extern "C" fn(NapiEnv, NapiValue, *const c_char, *mut NapiValue) -> NapiStatus;
type FnGetCbInfo = unsafe extern "C" fn(
    NapiEnv,
    NapiCallbackInfo,
    *mut usize,
    *mut NapiValue,
    *mut NapiValue,
    *mut *mut c_void,
) -> NapiStatus;
type FnTypeof = unsafe extern "C" fn(NapiEnv, NapiValue, *mut NapiValuetype) -> NapiStatus;
type FnIsArray = unsafe extern "C" fn(NapiEnv, NapiValue, *mut bool) -> NapiStatus;
type FnGetArrayLength = unsafe extern "C" fn(NapiEnv, NapiValue, *mut u32) -> NapiStatus;
type FnGetElement = unsafe extern "C" fn(NapiEnv, NapiValue, u32, *mut NapiValue) -> NapiStatus;
type FnGetValueBool = unsafe extern "C" fn(NapiEnv, NapiValue, *mut bool) -> NapiStatus;
type FnGetBoolean = unsafe extern "C" fn(NapiEnv, bool, *mut NapiValue) -> NapiStatus;
type FnGetNull = unsafe extern "C" fn(NapiEnv, *mut NapiValue) -> NapiStatus;
type FnGetValueBigintWords =
    unsafe extern "C" fn(NapiEnv, NapiValue, *mut c_int, *mut usize, *mut u64) -> NapiStatus;
type FnCreateBigintWords =
    unsafe extern "C" fn(NapiEnv, c_int, usize, *const u64, *mut NapiValue) -> NapiStatus;
type FnCreateBigintU64 = unsafe extern "C" fn(NapiEnv, u64, *mut NapiValue) -> NapiStatus;
type FnCreateBigintI64 = unsafe extern "C" fn(NapiEnv, i64, *mut NapiValue) -> NapiStatus;
type FnGetValueStringUtf8 =
    unsafe extern "C" fn(NapiEnv, NapiValue, *mut c_char, usize, *mut usize) -> NapiStatus;
type FnCreateStringUtf8 =
    unsafe extern "C" fn(NapiEnv, *const c_char, usize, *mut NapiValue) -> NapiStatus;
type FnCreateObject = unsafe extern "C" fn(NapiEnv, *mut NapiValue) -> NapiStatus;
type FnThrowError = unsafe extern "C" fn(NapiEnv, *const c_char, *const c_char) -> NapiStatus;
type FnIsExceptionPending = unsafe extern "C" fn(NapiEnv, *mut bool) -> NapiStatus;

struct NapiApi {
    create_function: FnCreateFunction,
    set_named_property: FnSetNamedProperty,
    get_named_property: FnGetNamedProperty,
    get_cb_info: FnGetCbInfo,
    typeof_val: FnTypeof,
    is_array: FnIsArray,
    get_array_length: FnGetArrayLength,
    get_element: FnGetElement,
    get_value_bool: FnGetValueBool,
    get_boolean: FnGetBoolean,
    get_null: FnGetNull,
    get_value_bigint_words: FnGetValueBigintWords,
    create_bigint_words: FnCreateBigintWords,
    create_bigint_uint64: FnCreateBigintU64,
    create_bigint_int64: FnCreateBigintI64,
    get_value_string_utf8: FnGetValueStringUtf8,
    create_string_utf8: FnCreateStringUtf8,
    create_object: FnCreateObject,
    throw_error: FnThrowError,
    throw_type_error: FnThrowError,
    throw_range_error: FnThrowError,
    is_exception_pending: FnIsExceptionPending,
}

// Function pointers resolved from the host Node.js binary are process-lifetime immutable.
unsafe impl Send for NapiApi {}
unsafe impl Sync for NapiApi {}

static NAPI: OnceLock<NapiApi> = OnceLock::new();

#[cfg(windows)]
#[link(name = "kernel32")]
extern "system" {
    fn GetModuleHandleA(lp_module_name: *const c_char) -> *mut c_void;
    fn GetProcAddress(h_module: *mut c_void, lp_proc_name: *const c_char) -> *const c_void;
}

#[cfg(unix)]
#[cfg_attr(target_os = "linux", link(name = "dl"))]
extern "C" {
    fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *mut c_void;
}

#[cfg(any(
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "dragonfly",
    target_os = "openbsd",
    target_os = "netbsd"
))]
const RTLD_DEFAULT: *mut c_void = -2isize as *mut c_void;

#[cfg(all(
    unix,
    not(any(
        target_os = "macos",
        target_os = "ios",
        target_os = "freebsd",
        target_os = "dragonfly",
        target_os = "openbsd",
        target_os = "netbsd"
    ))
))]
const RTLD_DEFAULT: *mut c_void = ptr::null_mut();

unsafe fn resolve_symbol(name: &CStr) -> Result<*const c_void, &'static str> {
    #[cfg(windows)]
    {
        let module = GetModuleHandleA(ptr::null());
        if module.is_null() {
            return Err("GetModuleHandleA(NULL) returned null");
        }
        let ptr = GetProcAddress(module, name.as_ptr());
        if ptr.is_null() {
            return Err("GetProcAddress failed to resolve a Node-API symbol");
        }
        Ok(ptr)
    }
    #[cfg(unix)]
    {
        let ptr = dlsym(RTLD_DEFAULT, name.as_ptr());
        if ptr.is_null() {
            return Err("dlsym(RTLD_DEFAULT, ...) failed to resolve a Node-API symbol");
        }
        Ok(ptr as *const c_void)
    }
}

macro_rules! load_sym {
    ($name:literal, $ty:ty) => {
        std::mem::transmute::<*const c_void, $ty>(resolve_symbol($name)?)
    };
}

unsafe fn load_api() -> Result<NapiApi, &'static str> {
    Ok(NapiApi {
        create_function: load_sym!(c"napi_create_function", FnCreateFunction),
        set_named_property: load_sym!(c"napi_set_named_property", FnSetNamedProperty),
        get_named_property: load_sym!(c"napi_get_named_property", FnGetNamedProperty),
        get_cb_info: load_sym!(c"napi_get_cb_info", FnGetCbInfo),
        typeof_val: load_sym!(c"napi_typeof", FnTypeof),
        is_array: load_sym!(c"napi_is_array", FnIsArray),
        get_array_length: load_sym!(c"napi_get_array_length", FnGetArrayLength),
        get_element: load_sym!(c"napi_get_element", FnGetElement),
        get_value_bool: load_sym!(c"napi_get_value_bool", FnGetValueBool),
        get_boolean: load_sym!(c"napi_get_boolean", FnGetBoolean),
        get_null: load_sym!(c"napi_get_null", FnGetNull),
        get_value_bigint_words: load_sym!(c"napi_get_value_bigint_words", FnGetValueBigintWords),
        create_bigint_words: load_sym!(c"napi_create_bigint_words", FnCreateBigintWords),
        create_bigint_uint64: load_sym!(c"napi_create_bigint_uint64", FnCreateBigintU64),
        create_bigint_int64: load_sym!(c"napi_create_bigint_int64", FnCreateBigintI64),
        get_value_string_utf8: load_sym!(c"napi_get_value_string_utf8", FnGetValueStringUtf8),
        create_string_utf8: load_sym!(c"napi_create_string_utf8", FnCreateStringUtf8),
        create_object: load_sym!(c"napi_create_object", FnCreateObject),
        throw_error: load_sym!(c"napi_throw_error", FnThrowError),
        throw_type_error: load_sym!(c"napi_throw_type_error", FnThrowError),
        throw_range_error: load_sym!(c"napi_throw_range_error", FnThrowError),
        is_exception_pending: load_sym!(c"napi_is_exception_pending", FnIsExceptionPending),
    })
}

fn api() -> Result<&'static NapiApi, &'static str> {
    if let Some(a) = NAPI.get() {
        return Ok(a);
    }
    let loaded = unsafe { load_api()? };
    let _ = NAPI.set(loaded);
    Ok(NAPI.get().expect("OnceLock initialized"))
}

fn status_err(status: NapiStatus, context: &str) -> NapiErr {
    if status == NAPI_PENDING_EXCEPTION {
        NapiErr::PendingException
    } else {
        NapiErr::Error(format!("Node-API error ({status}) in {context}"))
    }
}

fn sanitize_cstr(msg: &str) -> CString {
    let cleaned: Vec<u8> = msg.bytes().map(|b| if b == 0 { b' ' } else { b }).collect();
    CString::new(cleaned).unwrap_or_else(|_| CString::new("apex-napi error").expect("static cstr"))
}

/// Safe Node-API environment wrapper passed into kernel bindings.
pub struct Env {
    raw: NapiEnv,
    api: &'static NapiApi,
}

impl Env {
    fn from_raw(raw: NapiEnv) -> Result<Self, &'static str> {
        Ok(Self { raw, api: api()? })
    }

    pub fn export_fn(&self, exports: JsVal, name: &CStr, cb: NapiCallback) -> NapiResult<()> {
        let mut func: NapiValue = ptr::null_mut();
        let st = unsafe {
            (self.api.create_function)(
                self.raw,
                name.as_ptr(),
                NAPI_AUTO_LENGTH,
                cb,
                ptr::null_mut(),
                &mut func,
            )
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_create_function"));
        }
        self.set_prop(exports, name, JsVal(func))
    }

    pub fn get_cb_args<const N: usize>(&self, info: CbInfo) -> NapiResult<(usize, [JsVal; N])> {
        let mut argc = N;
        let mut raw_args = [ptr::null_mut(); N];
        let st = unsafe {
            (self.api.get_cb_info)(
                self.raw,
                info.0,
                &mut argc,
                raw_args.as_mut_ptr(),
                ptr::null_mut(),
                ptr::null_mut(),
            )
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_cb_info"));
        }
        let mut out = [JsVal(ptr::null_mut()); N];
        let copy_n = argc.min(N);
        for i in 0..copy_n {
            out[i] = JsVal(raw_args[i]);
        }
        Ok((argc, out))
    }

    pub fn typeof_val(&self, val: JsVal) -> NapiResult<NapiValuetype> {
        let mut ty: NapiValuetype = 0;
        let st = unsafe { (self.api.typeof_val)(self.raw, val.0, &mut ty) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_typeof"));
        }
        Ok(ty)
    }

    pub fn is_array(&self, val: JsVal) -> NapiResult<bool> {
        let mut res = false;
        let st = unsafe { (self.api.is_array)(self.raw, val.0, &mut res) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_is_array"));
        }
        Ok(res)
    }

    pub fn is_undefined(&self, val: JsVal) -> NapiResult<bool> {
        Ok(self.typeof_val(val)? == NAPI_UNDEFINED)
    }

    pub fn is_null(&self, val: JsVal) -> NapiResult<bool> {
        Ok(self.typeof_val(val)? == NAPI_NULL)
    }

    pub fn expect_object(&self, val: JsVal, what: &str) -> NapiResult<JsVal> {
        if self.typeof_val(val)? != NAPI_OBJECT || self.is_array(val)? {
            return Err(NapiErr::type_err(format!("{what} must be a plain object")));
        }
        Ok(val)
    }

    /// Check that `val` is a JS Array with length `<= max_len` in O(1) before reading any element.
    pub fn expect_array_len(&self, val: JsVal, what: &str, max_len: usize) -> NapiResult<usize> {
        if !self.is_array(val)? {
            return Err(NapiErr::type_err(format!("{what} must be an Array")));
        }
        let mut len: u32 = 0;
        let st = unsafe { (self.api.get_array_length)(self.raw, val.0, &mut len) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_array_length"));
        }
        let len = len as usize;
        if len > max_len {
            return Err(NapiErr::range_err(format!("{what}: {len} items, at most {max_len}")));
        }
        Ok(len)
    }

    pub fn get_element(&self, arr: JsVal, index: u32) -> NapiResult<JsVal> {
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe { (self.api.get_element)(self.raw, arr.0, index, &mut out) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_element"));
        }
        Ok(JsVal(out))
    }

    pub fn get_prop(&self, obj: JsVal, key: &CStr) -> NapiResult<JsVal> {
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe { (self.api.get_named_property)(self.raw, obj.0, key.as_ptr(), &mut out) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_named_property"));
        }
        Ok(JsVal(out))
    }

    pub fn get_prop_opt(&self, obj: JsVal, key: &CStr) -> NapiResult<Option<JsVal>> {
        let v = self.get_prop(obj, key)?;
        if self.is_undefined(v)? {
            Ok(None)
        } else {
            Ok(Some(v))
        }
    }

    pub fn get_prop_req(&self, obj: JsVal, key: &CStr, what: &str) -> NapiResult<JsVal> {
        self.get_prop_opt(obj, key)?
            .ok_or_else(|| NapiErr::type_err(format!("missing required field {what}")))
    }

    pub fn get_bool(&self, val: JsVal, what: &str) -> NapiResult<bool> {
        if self.typeof_val(val)? != NAPI_BOOLEAN {
            return Err(NapiErr::type_err(format!("{what} must be a boolean")));
        }
        let mut b = false;
        let st = unsafe { (self.api.get_value_bool)(self.raw, val.0, &mut b) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_value_bool"));
        }
        Ok(b)
    }

    /// Reads a UTF-8 JS string using a stack buffer fast path (< 124 bytes, 1 N-API call, 0 heap
    /// allocations) and enforces `max_bytes` before allocating for longer strings.
    pub fn get_string_capped(&self, val: JsVal, what: &str, max_bytes: usize) -> NapiResult<String> {
        if self.typeof_val(val)? != NAPI_STRING {
            return Err(NapiErr::type_err(format!("{what} must be a string")));
        }
        let mut stack = [0u8; STACK_STR_CAP];
        let mut copied: usize = 0;
        let st = unsafe {
            (self.api.get_value_string_utf8)(
                self.raw,
                val.0,
                stack.as_mut_ptr() as *mut c_char,
                STACK_STR_CAP,
                &mut copied,
            )
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_value_string_utf8"));
        }
        if copied < STACK_STR_COMPLETE_LIMIT {
            if copied > max_bytes {
                return Err(NapiErr::range_err(format!("{what} exceeds max length ({max_bytes} bytes)")));
            }
            return String::from_utf8(stack[..copied].to_vec())
                .map_err(|_| NapiErr::type_err(format!("{what} must be valid UTF-8")));
        }
        let mut total_len: usize = 0;
        let st = unsafe {
            (self.api.get_value_string_utf8)(self.raw, val.0, ptr::null_mut(), 0, &mut total_len)
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_value_string_utf8(len)"));
        }
        if total_len > max_bytes {
            return Err(NapiErr::range_err(format!("{what} exceeds max length ({max_bytes} bytes)")));
        }
        let mut buf = vec![0u8; total_len + 1];
        let mut written: usize = 0;
        let st = unsafe {
            (self.api.get_value_string_utf8)(
                self.raw,
                val.0,
                buf.as_mut_ptr() as *mut c_char,
                buf.len(),
                &mut written,
            )
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_value_string_utf8(full)"));
        }
        buf.truncate(written);
        String::from_utf8(buf).map_err(|_| NapiErr::type_err(format!("{what} must be valid UTF-8")))
    }

    /// Reads an exact decimal text value for HL ALO pricing: accepts a JS `string` or exact `BigInt`
    /// (converted to exact base-10 string), strictly refusing JS `number` floats and booleans.
    pub fn get_decimal_text(&self, val: JsVal, what: &str) -> NapiResult<String> {
        match self.typeof_val(val)? {
            NAPI_STRING => self.get_string_capped(val, what, 512),
            NAPI_BIGINT => {
                let v = self.get_i128(val, what)?;
                Ok(v.to_string())
            }
            _ => Err(NapiErr::type_err(format!(
                "{what} must be exact decimal text or BigInt (JS number floats are refused)"
            ))),
        }
    }

    fn read_bigint_words(&self, val: JsVal) -> NapiResult<(c_int, usize, [u64; 2])> {
        let mut sign_bit: c_int = 0;
        let mut words = [0u64; 2];
        let mut word_count: usize = 2;
        let st = unsafe {
            (self.api.get_value_bigint_words)(
                self.raw,
                val.0,
                &mut sign_bit,
                &mut word_count,
                words.as_mut_ptr(),
            )
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_value_bigint_words"));
        }
        Ok((sign_bit, word_count, words))
    }

    fn read_int_str_stack(&self, val: JsVal, what: &str) -> NapiResult<([u8; STACK_STR_CAP], usize)> {
        let mut stack = [0u8; STACK_STR_CAP];
        let mut copied: usize = 0;
        let st = unsafe {
            (self.api.get_value_string_utf8)(
                self.raw,
                val.0,
                stack.as_mut_ptr() as *mut c_char,
                STACK_STR_CAP,
                &mut copied,
            )
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_value_string_utf8(int)"));
        }
        if copied == 0 || copied > MAX_INT_STRING_BYTES || copied >= STACK_STR_COMPLETE_LIMIT {
            return Err(NapiErr::range_err(format!(
                "{what} must be a non-empty exact decimal integer string"
            )));
        }
        Ok((stack, copied))
    }

    /// Extracts an exact `u128` from JS `BigInt` or exact ASCII decimal string.
    /// Strictly refuses JS `number` (IEEE-754 float), `boolean`, `null`, `undefined`, etc.
    pub fn get_u128(&self, val: JsVal, what: &str) -> NapiResult<u128> {
        match self.typeof_val(val)? {
            NAPI_BIGINT => {
                let (sign, wc, words) = self.read_bigint_words(val)?;
                bigint_words_to_u128(sign, wc, words, what)
            }
            NAPI_STRING => {
                let (buf, len) = self.read_int_str_stack(val, what)?;
                let s = std::str::from_utf8(&buf[..len])
                    .map_err(|_| NapiErr::type_err(format!("{what} must be ASCII digits")))?;
                parse_exact_unsigned_str(s, what)
            }
            _ => Err(NapiErr::type_err(format!(
                "{what} must be a BigInt or exact integer string (JS number floats are refused)"
            ))),
        }
    }

    /// Extracts an exact `i128` from JS `BigInt` or exact ASCII decimal string.
    /// Strictly refuses JS `number` (IEEE-754 float), `boolean`, `null`, `undefined`, etc.
    pub fn get_i128(&self, val: JsVal, what: &str) -> NapiResult<i128> {
        match self.typeof_val(val)? {
            NAPI_BIGINT => {
                let (sign, wc, words) = self.read_bigint_words(val)?;
                bigint_words_to_i128(sign, wc, words, what)
            }
            NAPI_STRING => {
                let (buf, len) = self.read_int_str_stack(val, what)?;
                let s = std::str::from_utf8(&buf[..len])
                    .map_err(|_| NapiErr::type_err(format!("{what} must be ASCII digits")))?;
                parse_exact_signed_str(s, what)
            }
            _ => Err(NapiErr::type_err(format!(
                "{what} must be a BigInt or exact integer string (JS number floats are refused)"
            ))),
        }
    }

    pub fn get_u64(&self, val: JsVal, what: &str) -> NapiResult<u64> {
        let v = self.get_u128(val, what)?;
        u64::try_from(v).map_err(|_| NapiErr::range_err(format!("{what} out of u64 range")))
    }

    pub fn get_u32(&self, val: JsVal, what: &str) -> NapiResult<u32> {
        let v = self.get_u128(val, what)?;
        u32::try_from(v).map_err(|_| NapiErr::range_err(format!("{what} out of u32 range")))
    }

    pub fn get_u16(&self, val: JsVal, what: &str) -> NapiResult<u16> {
        let v = self.get_u128(val, what)?;
        u16::try_from(v).map_err(|_| NapiErr::range_err(format!("{what} out of u16 range")))
    }

    pub fn get_i64(&self, val: JsVal, what: &str) -> NapiResult<i64> {
        let v = self.get_i128(val, what)?;
        i64::try_from(v).map_err(|_| NapiErr::range_err(format!("{what} out of i64 range")))
    }

    pub fn get_i32(&self, val: JsVal, what: &str) -> NapiResult<i32> {
        let v = self.get_i128(val, what)?;
        i32::try_from(v).map_err(|_| NapiErr::range_err(format!("{what} out of i32 range")))
    }

    pub fn create_object(&self) -> NapiResult<JsVal> {
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe { (self.api.create_object)(self.raw, &mut out) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_create_object"));
        }
        Ok(JsVal(out))
    }

    pub fn set_prop(&self, obj: JsVal, key: &CStr, val: JsVal) -> NapiResult<()> {
        let st = unsafe { (self.api.set_named_property)(self.raw, obj.0, key.as_ptr(), val.0) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_set_named_property"));
        }
        Ok(())
    }

    pub fn create_bool(&self, v: bool) -> NapiResult<JsVal> {
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe { (self.api.get_boolean)(self.raw, v, &mut out) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_boolean"));
        }
        Ok(JsVal(out))
    }

    pub fn create_null(&self) -> NapiResult<JsVal> {
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe { (self.api.get_null)(self.raw, &mut out) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_get_null"));
        }
        Ok(JsVal(out))
    }

    pub fn create_string(&self, s: &str) -> NapiResult<JsVal> {
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe {
            (self.api.create_string_utf8)(self.raw, s.as_ptr() as *const c_char, s.len(), &mut out)
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_create_string_utf8"));
        }
        Ok(JsVal(out))
    }

    pub fn create_bigint_u32(&self, v: u32) -> NapiResult<JsVal> {
        self.create_bigint_u64(v as u64)
    }

    pub fn create_bigint_i32(&self, v: i32) -> NapiResult<JsVal> {
        self.create_bigint_i64(v as i64)
    }

    pub fn create_bigint_u64(&self, v: u64) -> NapiResult<JsVal> {
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe { (self.api.create_bigint_uint64)(self.raw, v, &mut out) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_create_bigint_uint64"));
        }
        Ok(JsVal(out))
    }

    pub fn create_bigint_i64(&self, v: i64) -> NapiResult<JsVal> {
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe { (self.api.create_bigint_int64)(self.raw, v, &mut out) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_create_bigint_int64"));
        }
        Ok(JsVal(out))
    }

    pub fn create_bigint_u128(&self, v: u128) -> NapiResult<JsVal> {
        if v <= u64::MAX as u128 {
            return self.create_bigint_u64(v as u64);
        }
        let words = [v as u64, (v >> 64) as u64];
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe { (self.api.create_bigint_words)(self.raw, 0, 2, words.as_ptr(), &mut out) };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_create_bigint_words(u128)"));
        }
        Ok(JsVal(out))
    }

    pub fn create_bigint_i128(&self, v: i128) -> NapiResult<JsVal> {
        if v >= i64::MIN as i128 && v <= i64::MAX as i128 {
            return self.create_bigint_i64(v as i64);
        }
        let sign_bit: c_int = if v < 0 { 1 } else { 0 };
        let mag = v.unsigned_abs();
        let words = [mag as u64, (mag >> 64) as u64];
        let word_count = if words[1] != 0 { 2 } else { 1 };
        let mut out: NapiValue = ptr::null_mut();
        let st = unsafe {
            (self.api.create_bigint_words)(self.raw, sign_bit, word_count, words.as_ptr(), &mut out)
        };
        if st != NAPI_OK {
            return Err(status_err(st, "napi_create_bigint_words(i128)"));
        }
        Ok(JsVal(out))
    }

    fn throw(&self, err: NapiErr) {
        if matches!(err, NapiErr::PendingException) {
            return;
        }
        let mut pending = false;
        let _ = unsafe { (self.api.is_exception_pending)(self.raw, &mut pending) };
        if pending {
            return;
        }
        match err {
            NapiErr::Type(msg) => {
                let c = sanitize_cstr(&msg);
                unsafe { (self.api.throw_type_error)(self.raw, ptr::null(), c.as_ptr()) };
            }
            NapiErr::Range(msg) => {
                let c = sanitize_cstr(&msg);
                unsafe { (self.api.throw_range_error)(self.raw, ptr::null(), c.as_ptr()) };
            }
            NapiErr::Error(msg) => {
                let c = sanitize_cstr(&msg);
                unsafe { (self.api.throw_error)(self.raw, ptr::null(), c.as_ptr()) };
            }
            NapiErr::PendingException => {}
        }
    }
}

/// Panic-safe FFI trampoline for every exported Node-API callback.
///
/// # Safety
/// Must only be called by the Node.js runtime with valid `raw_env` and `info` pointers belonging
/// to the active N-API callback scope.
pub unsafe fn trampoline<F>(raw_env: NapiEnv, info: NapiCallbackInfo, f: F) -> NapiValue
where
    F: FnOnce(&Env, CbInfo) -> NapiResult<JsVal>,
{
    let env = match Env::from_raw(raw_env) {
        Ok(e) => e,
        Err(_) => return ptr::null_mut(),
    };
    let cb_info = CbInfo(info);
    match catch_unwind(AssertUnwindSafe(|| f(&env, cb_info))) {
        Ok(Ok(val)) => val.0,
        Ok(Err(err)) => {
            env.throw(err);
            ptr::null_mut()
        }
        Err(_) => {
            env.throw(NapiErr::error("apex-napi internal panic (caught safely)"));
            ptr::null_mut()
        }
    }
}

/// Panic-safe module initializer trampoline called by `napi_register_module_v1`.
///
/// # Safety
/// Must only be called by the Node.js runtime during `napi_register_module_v1` with valid
/// `raw_env` and `raw_exports` pointers.
pub unsafe fn init_module<F>(raw_env: NapiEnv, raw_exports: NapiValue, register: F) -> NapiValue
where
    F: FnOnce(&Env, JsVal) -> NapiResult<()>,
{
    let env = match Env::from_raw(raw_env) {
        Ok(e) => e,
        Err(_) => return ptr::null_mut(),
    };
    let exports = JsVal(raw_exports);
    match catch_unwind(AssertUnwindSafe(|| register(&env, exports))) {
        Ok(Ok(())) => raw_exports,
        Ok(Err(err)) => {
            env.throw(err);
            ptr::null_mut()
        }
        Err(_) => {
            env.throw(NapiErr::error("apex-napi module init panic (caught safely)"));
            ptr::null_mut()
        }
    }
}

// ------------------------------------------------------------------------------------------------ pure integer codecs
pub fn bigint_words_to_u128(sign_bit: c_int, word_count: usize, words: [u64; 2], what: &str) -> NapiResult<u128> {
    if word_count > 2 {
        return Err(NapiErr::range_err(format!("{what} out of u128 range")));
    }
    let mag: u128 = match word_count {
        0 => 0,
        1 => words[0] as u128,
        2 => (words[0] as u128) | ((words[1] as u128) << 64),
        _ => unreachable!(),
    };
    if sign_bit != 0 && mag != 0 {
        return Err(NapiErr::range_err(format!("{what} must be non-negative")));
    }
    Ok(mag)
}

pub fn bigint_words_to_i128(sign_bit: c_int, word_count: usize, words: [u64; 2], what: &str) -> NapiResult<i128> {
    if word_count > 2 {
        return Err(NapiErr::range_err(format!("{what} out of i128 range")));
    }
    let mag: u128 = match word_count {
        0 => 0,
        1 => words[0] as u128,
        2 => (words[0] as u128) | ((words[1] as u128) << 64),
        _ => unreachable!(),
    };
    if sign_bit == 0 {
        if mag > i128::MAX as u128 {
            return Err(NapiErr::range_err(format!("{what} exceeds i128::MAX")));
        }
        Ok(mag as i128)
    } else if mag == 0 {
        Ok(0)
    } else if mag == (1u128 << 127) {
        Ok(i128::MIN)
    } else if mag < (1u128 << 127) {
        Ok(-(mag as i128))
    } else {
        Err(NapiErr::range_err(format!("{what} below i128::MIN")))
    }
}

pub fn parse_exact_unsigned_str(s: &str, what: &str) -> NapiResult<u128> {
    if s.is_empty() || s.len() > MAX_INT_STRING_BYTES || !s.bytes().all(|b| b.is_ascii_digit()) {
        return Err(NapiErr::type_err(format!(
            "{what} must be an exact non-negative base-10 integer string"
        )));
    }
    s.parse::<u128>()
        .map_err(|_| NapiErr::range_err(format!("{what} out of u128 range")))
}

pub fn parse_exact_signed_str(s: &str, what: &str) -> NapiResult<i128> {
    if s.is_empty() || s.len() > MAX_INT_STRING_BYTES {
        return Err(NapiErr::type_err(format!(
            "{what} must be an exact signed base-10 integer string"
        )));
    }
    let digits = s.strip_prefix('-').unwrap_or(s);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err(NapiErr::type_err(format!(
            "{what} must be an exact signed base-10 integer string"
        )));
    }
    s.parse::<i128>()
        .map_err(|_| NapiErr::range_err(format!("{what} out of i128 range")))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bigint_word_decoding_handles_exact_128bit_boundaries() {
        assert_eq!(bigint_words_to_u128(0, 0, [0, 0], "x"), Ok(0));
        assert_eq!(bigint_words_to_u128(0, 1, [42, 0], "x"), Ok(42));
        assert_eq!(bigint_words_to_u128(0, 2, [u64::MAX, u64::MAX], "x"), Ok(u128::MAX));
        assert!(bigint_words_to_u128(1, 1, [1, 0], "x").is_err());
        assert!(bigint_words_to_u128(0, 3, [0, 0], "x").is_err());

        assert_eq!(bigint_words_to_i128(0, 0, [0, 0], "x"), Ok(0));
        assert_eq!(bigint_words_to_i128(1, 0, [0, 0], "x"), Ok(0));
        assert_eq!(bigint_words_to_i128(0, 2, [u64::MAX, i64::MAX as u64], "x"), Ok(i128::MAX));
        assert_eq!(bigint_words_to_i128(1, 2, [0, 1u64 << 63], "x"), Ok(i128::MIN));
        assert_eq!(bigint_words_to_i128(1, 1, [1, 0], "x"), Ok(-1));
        assert!(bigint_words_to_i128(0, 2, [0, 1u64 << 63], "x").is_err());
        assert!(bigint_words_to_i128(1, 2, [1, 1u64 << 63], "x").is_err());
        assert!(bigint_words_to_i128(0, 3, [0, 0], "x").is_err());
    }

    #[test]
    fn exact_integer_string_parsing_rejects_floats_and_formatting_tricks() {
        assert_eq!(parse_exact_unsigned_str("0", "x"), Ok(0));
        assert_eq!(parse_exact_unsigned_str("340282366920938463463374607431768211455", "x"), Ok(u128::MAX));
        for bad in ["", "-", "-1", "+1", "1.0", "1e5", " 1", "1 ", "1_000", "0x10", "NaN", "340282366920938463463374607431768211456"] {
            assert!(parse_exact_unsigned_str(bad, "x").is_err(), "should fail: {bad:?}");
        }

        assert_eq!(parse_exact_signed_str("-170141183460469231731687303715884105728", "x"), Ok(i128::MIN));
        assert_eq!(parse_exact_signed_str("170141183460469231731687303715884105727", "x"), Ok(i128::MAX));
        assert_eq!(parse_exact_signed_str("-0", "x"), Ok(0));
        for bad in ["", "-", "+1", "1.5", "1e2", " -1", "-1 ", "1_0", "--1", "-170141183460469231731687303715884105729", "170141183460469231731687303715884105728"] {
            assert!(parse_exact_signed_str(bad, "x").is_err(), "should fail: {bad:?}");
        }
    }
}
