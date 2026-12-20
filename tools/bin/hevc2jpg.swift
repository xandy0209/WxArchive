import Foundation
import VideoToolbox
import CoreMedia
import CoreVideo
import CoreImage
import ImageIO
import UniformTypeIdentifiers

// usage: hevc2jpg <input.wxgf-or-annexb> <output.jpg>
func findStartCodes(_ data: [UInt8]) -> [Int] {
    var res: [Int] = []
    var i = 0
    let n = data.count
    while i + 2 < n {
        if data[i] == 0 && data[i+1] == 0 && data[i+2] == 1 {
            var s = i
            if i > 0 && data[i-1] == 0 { s = i - 1 }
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
        var p = s
        while p < data.count && data[p] == 0 { p += 1 } // skip leading zeros incl. start code 0x01
        // now data[p] is 0x01 for start code; skip it
        p += 1
        let end = (idx + 1 < sc.count) ? sc[idx + 1] : data.count
        if p < end {
            let nal = Array(data[p..<end])
            let t = (nal[0] >> 1) & 0x3F
            out.append((t, nal))
        }
    }
    return out
}

func main() {
    let args = CommandLine.arguments
    if args.count < 3 {
        FileHandle.standardError.write("usage: hevc2jpg <in> <out.jpg>\n".data(using: .utf8)!)
        exit(2)
    }
    let inPath = args[1], outPath = args[2]
    guard let raw = try? Data(contentsOf: URL(fileURLWithPath: inPath)) else {
        FileHandle.standardError.write("read fail\n".data(using: .utf8)!)
        exit(1)
    }
    var bytes = [UInt8](raw)
    // locate first Annex-B start code with plausible HEVC NAL header (VPS/SPS/PPS/SEI/slice)
    var startIdx = -1
    let sc = findStartCodes(bytes)
    for s in sc {
        var p = s
        while p < bytes.count && bytes[p] == 0 { p += 1 }
        p += 1
        if p + 1 < bytes.count {
            let t = (bytes[p] >> 1) & 0x3F
            if [32, 33, 34, 39, 19, 20, 21, 1, 0].contains(t) {
                startIdx = s
                break
            }
        }
    }
    if startIdx < 0 {
        FileHandle.standardError.write("no HEVC start code found\n".data(using: .utf8)!)
        exit(3)
    }
    let stream = Array(bytes[startIdx...])
    let nals = parseNALs(stream)
    if nals.isEmpty {
        FileHandle.standardError.write("no NALs\n".data(using: .utf8)!)
        exit(3)
    }

    var vps: [UInt8]? = nil, sps: [UInt8]? = nil, pps: [UInt8]? = nil
    for n in nals {
        if n.type == 32 { vps = n.body }
        else if n.type == 33 { sps = n.body }
        else if n.type == 34 { pps = n.body }
    }
    guard let v = vps, let s = sps, let p = pps else {
        FileHandle.standardError.write("missing VPS/SPS/PPS\n".data(using: .utf8)!)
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
        FileHandle.standardError.write("CMVideoFormatDescriptionCreateFromHEVCParameterSets failed: \(st)\n".data(using: .utf8)!)
        exit(5)
    }

    // group VCL NALs into access units
    var aus: [[(type: UInt8, body: [UInt8])]] = []
    var cur: [(type: UInt8, body: [UInt8])] = []
    for n in nals {
        let isVCL = n.type < 32
        if isVCL {
            let firstSlice: Bool
            if n.body.count > 2 { firstSlice = (n.body[2] & 0x80) != 0 } else { firstSlice = true }
            if !cur.isEmpty && firstSlice {
                aus.append(cur); cur = []
            }
            cur.append(n)
        }
    }
    if !cur.isEmpty { aus.append(cur) }
    if aus.isEmpty {
        FileHandle.standardError.write("no VCL NALs\n".data(using: .utf8)!)
        exit(6)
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
    var bestData: Data? = nil
    var bestScore = -1.0
    var frameIdx = 0
    for au in aus {
        var sample = Data()
        for n in au {
            var len = UInt32(n.body.count).bigEndian
            withUnsafeBytes(of: &len) { sample.append(contentsOf: $0) }
            sample.append(contentsOf: n.body)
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
            duration: CMTime(value: 1, timescale: 30),
            presentationTimeStamp: CMTime(value: CMTimeValue(frameIdx), timescale: 30),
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
        guard let cg = ciCtx.createCGImage(ci, from: ci.extent) else { continue }
        // score: non-white ratio
        let w = cg.width, h = cg.height
        var score = 0.0
        if let dp = pb as CVPixelBuffer? {
            CVPixelBufferLockBaseAddress(dp, .readOnly)
            if let base = CVPixelBufferGetBaseAddress(dp) {
                let bpr = CVPixelBufferGetBytesPerRow(dp)
                let ptr = base.assumingMemoryBound(to: UInt8.self)
                var nonWhite = 0, total = 0
                let step = max(1, h / 64)
                for y in stride(from: 0, to: h, by: step) {
                    let row = ptr + y * bpr
                    for x in stride(from: 0, to: w, by: max(1, w / 64)) {
                        let b = Int(row[x*4]); let g = Int(row[x*4+1]); let r = Int(row[x*4+2])
                        if r < 240 || g < 240 || b < 240 { nonWhite += 1 }
                        total += 1
                    }
                }
                if total > 0 { score = Double(nonWhite) / Double(total) }
            }
            CVPixelBufferUnlockBaseAddress(dp, .readOnly)
        }
        let mut = NSMutableData()
        if let dest = CGImageDestinationCreateWithData(mut as CFMutableData, UTType.jpeg.identifier as CFString, 1, nil) {
            CGImageDestinationAddImage(dest, cg, [kCGImageDestinationLossyCompressionQuality: 0.88] as CFDictionary)
            CGImageDestinationFinalize(dest)
            let d = mut as Data
            if d.count > 500 && score > bestScore {
                bestScore = score
                bestData = d
            }
        }
    }
    guard let out = bestData else {
        FileHandle.standardError.write("decode produced no image\n".data(using: .utf8)!)
        exit(8)
    }
    do {
        try out.write(to: URL(fileURLWithPath: outPath))
    } catch {
        FileHandle.standardError.write("write fail: \(error)\n".data(using: .utf8)!)
        exit(9)
    }
    print("ok frames=\(frameIdx) score=\(String(format: "%.3f", bestScore)) bytes=\(out.count)")
}

main()
