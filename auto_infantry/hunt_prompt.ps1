$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -AssemblyName System.Drawing
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime] | Out-Null
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1

# Wait for the typed Windows OCR operation inside the short-lived recognition process.
function Wait-OcrOperation($operation, $resultType) {
    $task = $asTask.MakeGenericMethod($resultType).Invoke($null, @($operation))
    $task.GetAwaiter().GetResult()
}

# Keep the game frame in memory and read only the dialog and its cost.
function Read-PromptLines($bytes) {
    $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
    $writer = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForWrite($stream)
    $writer.Write($bytes, 0, $bytes.Length)
    $writer.Flush()
    $stream.Seek(0)
    $decoder = Wait-OcrOperation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Wait-OcrOperation ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $result = Wait-OcrOperation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    foreach ($textLine in $result.Lines) {
        $boxes = @(foreach ($word in $textLine.Words) { $word.BoundingRect })
        [pscustomobject]@{ text = $textLine.Text -replace '\s',''; x = $boxes[0].X; y = $boxes[0].Y
            right = $boxes[-1].X + $boxes[-1].Width; height = $boxes[0].Height }
    }
}

# Isolate the light digits from the gold button. The icon confuses whole-screen OCR.
function Read-OrderCost($frame, $rect, $factor) {
    $zoom = [Drawing.Bitmap]::new(92*$factor,36*$factor)
    $graphics = [Drawing.Graphics]::FromImage($zoom)
    $graphics.DrawImage($frame,[Drawing.Rectangle]::new(0,0,$zoom.Width,$zoom.Height),$rect,[Drawing.GraphicsUnit]::Pixel)
    for ($x=0;$x -lt $zoom.Width;$x++) {
        for ($y=0;$y -lt $zoom.Height;$y++) {
            $pixel=$zoom.GetPixel($x,$y)
            if ($pixel.B -gt 158 -or ($pixel.R -gt 175 -and $pixel.G -lt 95)) { $zoom.SetPixel($x,$y,[Drawing.Color]::Black) }
            else { $zoom.SetPixel($x,$y,[Drawing.Color]::White) }
        }
    }
    $out = [IO.MemoryStream]::new()
    $zoom.Save($out,[Drawing.Imaging.ImageFormat]::Png)
    $lines = @(Read-PromptLines $out.ToArray())
    if ($lines.Count -eq 1) { return $lines[0].text }
}

# Match both sentences and the confirmation button. All coordinates scale with the text width.
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$bytes = [Convert]::FromBase64String([Console]::ReadLine())
$lines = @(Read-PromptLines $bytes)
$body = @($lines | Where-Object { $_.text -match '^目标位置在其他玩家势力范围内[，,]无法到达[，,]?$' })
$question = @($lines | Where-Object { $_.text -match '^使用疾行令可无视势力范围[，,]是否使用[？?]?$' })
if (!$body.Count -and !$question.Count) { return }
if ($body.Count -ne 1 -or $question.Count -ne 1) { throw 'Ambiguous prompt' }
$scale = ($body[0].right - $body[0].x) / 443.0
$cx = [int]($body[0].x + 227 * $scale)
$cy = [int]($body[0].y + 122 * $scale)
$confirm = @($lines | Where-Object { $_.text.StartsWith('确认') -and
    [Math]::Abs($_.x - $cx + 78 * $scale) -lt 12 * $scale -and
    [Math]::Abs($_.y - $cy + 10 * $scale) -lt 8 * $scale })
if ([Math]::Abs($question[0].y - $body[0].y - 34 * $scale) -gt 9 * $scale -or
    [Math]::Abs($question[0].x - $body[0].x - 20 * $scale) -gt 12 * $scale) { throw 'Unexpected layout' }
$inputStream = [IO.MemoryStream]::new($bytes)
$frame = [Drawing.Bitmap]::new($inputStream)
if ($confirm.Count -ne 1) {
    # Normalize the entire dialog so the text engine sees both Chinese context and the button.
    $dialog = [Drawing.Bitmap]::new(570,310)
    $source = [Drawing.Rectangle]::new([int]($cx-285*$scale),[int]($cy-240*$scale),[int](570*$scale),[int](310*$scale))
    $graphics = [Drawing.Graphics]::FromImage($dialog)
    $graphics.DrawImage($frame,[Drawing.Rectangle]::new(0,0,570,310),$source,[Drawing.GraphicsUnit]::Pixel)
    $out = [IO.MemoryStream]::new()
    $dialog.Save($out,[Drawing.Imaging.ImageFormat]::Png)
    $labels = @(Read-PromptLines $out.ToArray() | Where-Object {
        $_.text.StartsWith('确认') -and [Math]::Abs($_.x-207) -lt 20 -and [Math]::Abs($_.y-230) -lt 9
    })
    if ($labels.Count -ne 1) { throw 'Confirmation unavailable' }
}
$rect = [Drawing.Rectangle]::new([int]($cx+3*$scale),[int]($cy-17*$scale),[int](92*$scale),[int](36*$scale))
$costs = @(foreach ($factor in 2,3,4,5,6) { Read-OrderCost $frame $rect $factor })
$votes = @($costs | Where-Object { $_ -cmatch '^(0|[1-9][0-9]{0,7})/1$' } | Group-Object |
    Where-Object { $_.Count -ge 3 -or ($_.Name -eq '0/1' -and $_.Count -ge 2) })
if ($votes.Count -ne 1) { throw 'Unreadable quantity or cost' }
$stock = [int]($votes[0].Name.Split('/')[0])
$x = [int]($cx-50*$scale)
$y = $cy
if ($stock -eq 0) {
    # Only dismiss when the four light arms of the title-bar cross are present.
    $x = [int]($cx+242*$scale)
    $y = [int]($cy-205*$scale)
    foreach ($dx in -7,7) {
        foreach ($dy in -7,7) {
            if ($frame.GetPixel([int]($x+$dx*$scale),[int]($y+$dy*$scale)).R -lt 145) { throw 'Close icon unavailable' }
        }
    }
}
[pscustomobject]@{ stock=$stock; x=$x; y=$y; width=$frame.Width; height=$frame.Height } | ConvertTo-Json -Compress
