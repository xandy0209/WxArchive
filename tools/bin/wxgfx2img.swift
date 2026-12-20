import Foundation
import VideoToolbox
import CoreMedia
import CoreVideo
import CoreImage
import ImageIO
import UniformTypeIdentifiers

// usage: wxgfx2img <input.wxgf> <output.(jpg|gif)>
// 微信表情 wxgf 容器：内含裸 HEVC/H.265 Annex-B 码流（VPS/SPS/PPS + 若干帧），可能夹杂容器元数据块
// （元数据块里也有 00 00 01 之类的伪起始码，用 NAL 头合法性过滤：forbidden_zero_bit=0 且 temporal_id_plus1!=0）。
// 单帧 → JPEG；多帧 → 动画 GIF（100ms/帧，无限循环）。

func findStartCodes(_ data: [UInt8]) -> [Int] {
    var res: [Int] = []
    var i = 0
    let n = data.count
    while i + 2 < n {
        if data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 1 {
            var s = i
            if i > 0 && data[i - 1] == 0 { s = i - 1 }
            res.append(s)
            i += 3
        } else {
            i += 1
        }
    }
    return res
}

func parseNALs(_ data: [UInt8]) -> [(type: UInt8, body: [UInt8])] {
    let sc = findStartCodes(data)
    if sc.isEmpty { return [] }
    var out: [(UInt8, [UInt8])] = []
    for (idx, s) in sc.enumerated() {
        let end = (idx + 1 < sc.count) ? sc[idx + 1] : data.count
        var p = s
        while p < end && data[p] == 0 { p += 1 }
        if p >= end || data[p] != 1 { continue }
        p += 1
        if p >= end { continue }
        let nal = Array(data[p..<end])
        if nal.count < 2 { continue }
        // 合法性过滤：forbidden_zero_bit 必须为 0；nuh_temporal_id_plus1 必须非 0
        if (nal[0] & 0x80) != 0 { continue }
        if (nal[1] & 0x07) == 0 { continue }
        let t = (nal[0] >> 1) & 0x3F
        out.append((t, nal))
    }
    return out
}

func main() {
    let args = CommandLine.arguments
    if args.count < 3 {
        FileHandle.standardError.write("usage: wxgfx2img <in.wxgf> <out.jpg|out.gif>\n".data(using: .utf8)!)
        exit(2)
    }
    let inPath = args[1], outPath = args[2]
    guard let raw = try? Data(contentsOf: URL(fileURLWithPath: inPath)) else {
        FileHandle.standardError.write("read fail\n".data(using: .utf8)!)
        exit(1)
    }
    let bytes = [UInt8](raw)
    let nals = parseNALs(bytes)
    if nals.isEmpty {
        FileHandle.standardError.write("no NALs\n".data(using: .utf8)!)
        exit(3)
    }
    // 找 VPS 起始位置（要求随后出现 SPS/PPS）
    var startIdx = -1
    for i in 0..<nals.count where nals[i].type == 32 {
        var hasS = false, hasP = false
        var j = i + 1
        while j < min(nals.count, i + 12) {
            if nals[j].type == 33 { hasS = true }
            if nals[j].type == 34 { hasP = true }
            if hasS && hasP { break }
            j += 1
        }
        if hasS && hasP { startIdx = i; break }
    }
    if startIdx < 0 {
        FileHandle.standardError.write("no VPS/SPS/PPS\n".data(using: .utf8)!)
        exit(4)
    }
    var vps: [UInt8]? = nil, sps: [UInt8]? = nil, pps: [UInt8]? = nil
    var aus: [[[UInt8]]] = []
    var cur: [[UInt8]] = []
    for i in startIdx..<nals.count {
        let n = nals[i]
        if n.type == 32 { vps = n.body; continue }
        if n.type == 33 { sps = n.body; continue }
        if n.type == 34 { pps = n.body; continue }
        if n.type == 39 || n.type == 40 { continue } // SEI
        if n.type < 32 {
            let firstSlice: Bool
            if n.body.count > 2 { firstSlice = (n.body[2] & 0x80) != 0 } else { firstSlice = true }
            if !cur.isEmpty && firstSlice {
                aus.append(cur); cur = []
            }
            cur.append(n.body)
        }
    }
    if !cur.isEmpty { aus.append(cur) }
    guard let v = vps, let s = sps, let p = pps, !aus.isEmpty else {
        FileHandle.standardError.write("missing parameter sets or slices\n".data(using: .utf8)!)
        exit(4)
    }

    var ptrs: [UnsafePointer<UInt8>] = []
    var sizes: [Int] = []
    var hold: [UnsafeMutablePointer<UInt8>] = []
    for ps in [v, s, p] {
        let buf = UnsafeMutablePointer<UInt8>.allocate(capacity: ps.count)
        ps.withUnsafeBufferPointer { src in
            buf.initialize(from: src.baseAddress!, count: ps.count)
        }
        hold.append(buf)
        ptrs.append(UnsafePointer(buf))
        sizes.append(ps.count)
    }
    var formatDesc: CMFormatDescription?
    let st = CMVideoFormatDescriptionCreateFromHEVCParameterSets(
        allocator: kCFAllocatorDefault, parameterSetCount: ptrs.count,
        parameterSetPointers: ptrs, parameterSetSizes: sizes,
        nalUnitHeaderLength: 4, extensions: nil, formatDescriptionOut: &formatDesc)
    guard st == noErr, let fd = formatDesc else {
        FileHandle.standardError.write("CMVideoFormatDescription failed: \(st)\n".data(using: .utf8)!)
        exit(5)
    }
    var session: VTDecompressionSession?
    let attrs: [String: Any] = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
    let st2 = VTDecompressionSessionCreate(
        allocator: kCFAllocatorDefault, formatDescription: fd,
        decoderSpecification: nil, imageBufferAttributes: attrs as CFDictionary,
        outputCallback: nil, decompressionSessionOut: &session)
    guard st2 == noErr, let sess = session else {
        FileHandle.standardError.write("VTDecompressionSessionCreate failed: \(st2)\n".data(using: .utf8)!)
        exit(7)
    }

    let ciCtx = CIContext(options: nil)
    var cgFrames: [CGImage] = []
    var frameIdx = 0
    for au in aus {
        var sample = Data()
        for body in au {
            var len = UInt32(body.count).bigEndian
            withUnsafeBytes(of: &len) { sample.append(contentsOf: $0) }
            sample.append(contentsOf: body)
        }
        var blockBuffer: CMBlockBuffer?
        let bst = CMBlockBufferCreateWithMemoryBlock(
            allocator: kCFAllocatorDefault, memoryBlock: nil, blockLength: sample.count,
            blockAllocator: kCFAllocatorDefault, customBlockSource: nil,
            offsetToData: 0, dataLength: sample.count, flags: 0, blockBufferOut: &blockBuffer)
        if bst != noErr || blockBuffer == nil { continue }
        let _ = sample.withUnsafeBytes { ptr -> OSStatus in
            CMBlockBufferReplaceDataBytes(with: ptr.baseAddress!, blockBuffer: blockBuffer!,
                                          offsetIntoDestination: 0, dataLength: sample.count)
        }
        var timing = CMSampleTimingInfo(
            duration: CMTime(value: 1, timescale: 10),
            presentationTimeStamp: CMTime(value: CMTimeValue(frameIdx), timescale: 10),
            decodeTimeStamp: .invalid)
        var sampleSize = sample.count
        var sb: CMSampleBuffer?
        let cst = CMSampleBufferCreateReady(
            allocator: kCFAllocatorDefault, dataBuffer: blockBuffer, formatDescription: fd,
            sampleCount: 1, sampleTimingEntryCount: 1, sampleTimingArray: &timing,
            sampleSizeEntryCount: 1, sampleSizeArray: &sampleSize, sampleBufferOut: &sb)
        if cst != noErr || sb == nil { continue }
        let sem = DispatchSemaphore(value: 0)
        var got: CVImageBuffer? = nil
        let dst = VTDecompressionSessionDecodeFrame(
            sess, sampleBuffer: sb!, flags: [._EnableAsynchronousDecompression],
            infoFlagsOut: nil) { status, flags, imageBuffer, pts, dur in
                if status == noErr, let ib = imageBuffer { got = ib }
                sem.signal()
        }
        if dst != noErr { continue }
        _ = sem.wait(timeout: .now() + 5.0)
        frameIdx += 1
        guard let pb = got else { continue }
        let ci = CIImage(cvPixelBuffer: pb)
        if let cg = ciCtx.createCGImage(ci, from: ci.extent) {
            cgFrames.append(cg)
        }
    }
    if cgFrames.isEmpty {
        FileHandle.standardError.write("decode produced no image\n".data(using: .utf8)!)
        exit(8)
    }
    let outURL = URL(fileURLWithPath: outPath)
    if cgFrames.count == 1 {
        // 静态：JPEG
        let mut = NSMutableData()
        if let dest = CGImageDestinationCreateWithData(mut as CFMutableData, UTType.jpeg.identifier as CFString, 1, nil) {
            CGImageDestinationAddImage(dest, cgFrames[0], [kCGImageDestinationLossyCompressionQuality: 0.9] as CFDictionary)
            CGImageDestinationFinalize(dest)
            do { try (mut as Data).write(to: outURL) } catch {
                FileHandle.standardError.write("write fail: \(error)\n".data(using: .utf8)!)
                exit(9)
            }
            print("ok frames=\(frameIdx) decoded=\(cgFrames.count) bytes=\(mut.length) kind=jpg")
            exit(0)
        }
        exit(9)
    }
    // 多帧：动画 GIF
    let mut = NSMutableData()
    guard let dest = CGImageDestinationCreateWithData(mut as CFMutableData, UTType.gif.identifier as CFString, cgFrames.count, nil) else {
        FileHandle.standardError.write("gif dest failed\n".data(using: .utf8)!)
        exit(9)
    }
    let gifProps: [String: Any] = [
        kCGImagePropertyGIFDictionary as String: [
            kCGImagePropertyGIFLoopCount as String: 0,
            kCGImagePropertyGIFHasGlobalColorMap as String: true
        ]
    ]
    CGImageDestinationSetProperties(dest, gifProps as CFDictionary)
    let frameProps: [String: Any] = [
        kCGImagePropertyGIFDictionary as String: [
            kCGImagePropertyGIFDelayTime as String: 0.1,
            kCGImagePropertyGIFUnclampedDelayTime as String: 0.1
        ]
    ]
    for cg in cgFrames {
        CGImageDestinationAddImage(dest, cg, frameProps as CFDictionary)
    }
    if !CGImageDestinationFinalize(dest) {
        FileHandle.standardError.write("gif finalize failed\n".data(using: .utf8)!)
        exit(9)
    }
    do { try (mut as Data).write(to: outURL) } catch {
        FileHandle.standardError.write("write fail: \(error)\n".data(using: .utf8)!)
        exit(9)
    }
    print("ok frames=\(frameIdx) decoded=\(cgFrames.count) bytes=\(mut.length) kind=gif")
}

main()
