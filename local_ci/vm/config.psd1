# 虛擬機設定。要改值請複製成 config.local.psd1（不進版控），只寫要覆蓋的鍵。
@{
    VmName       = 'gs-ci'
    Root         = 'D:\gs-ci'   # 請放在 SSD；傳統硬碟會讓編譯與安裝慢好幾倍
    Cpu          = 16
    MemoryGB     = 48
    DiskGB       = 200
    HostReserveMemoryGB = 16      # 開機前，主機扣掉虛擬機後至少要剩這麼多
    SwitchName   = 'gs-ci-nat'
    NatPrefix    = '10.231.77.0/24'
    HostIp       = '10.231.77.1'
    GuestIp      = '10.231.77.10'
    Dns          = @('1.1.1.1', '8.8.8.8')
    ConvertDistro = 'Ubuntu-24.04' # 只用來轉檔，在拋棄式容器內執行
    ImageUrl     = 'https://cloud-images.ubuntu.com/releases/26.04/release-20261212/ubuntu-26.04-server-cloudimg-amd64.img'
    ImageSha256  = '3deac6366b7ab3a2f0c60e96292362ec707ea245c8a5d3cbdff02f5afaa6f1c0'
    ActUrl       = 'https://github.com/nektos/act/releases/download/v0.2.99/act_Linux_x86_64.tar.gz'
    ActSha256    = '244abf6b011257ae959be907d618a8243863991020190c9107e151b545e32cdd'
    ProbeImage   = 'ubuntu@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd'
    # 用來確認「連不到內網」的目標，格式 位址:埠。實際值只寫在 config.local.psd1。
    BlockedTargets = @()
    # 自動觸發的對象，格式 組織/repo。實際值只寫在 config.local.psd1。
    Repo = ''
    # 重建完成後要另外執行的腳本（完整路徑），例如監控台的安裝；留空就不執行。
    AfterRebuild = ''
}
