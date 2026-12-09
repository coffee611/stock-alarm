name: Stock Alarm

on:
  schedule:
    # Morning backup 11:47 KST
    - cron: '47 2 * * 1-5'
    # Evening backup 19:00 KST
    - cron: '0 10 * * 1-5'

  workflow_dispatch:
    inputs:
      mode:
        description: 'Execution mode'
        type: choice
        required: true
        default: probe
        options:
          - probe
          - main
          - intraday
      data_source:
        description: 'auto / krx / naver / naver_first'
        type: choice
        required: true
        default: auto
        options:
          - auto
          - krx
          - naver
          - naver_first
      force:
        description: 'Manual only: bypass closed-market check'
        type: boolean
        required: false
        default: false
      trigger_source:
        description: 'manual = user / external = approved scheduler'
        type: choice
        required: true
        default: manual
        options:
          - manual
          - external

permissions:
  contents: write

concurrency:
  group: stock-alarm-history
  cancel-in-progress: false

jobs:
  stock-alarm:
    runs-on: ubuntu-latest
    timeout-minutes: 120
    env:
      TZ: Asia/Seoul
      TG_TOKEN: ${{ secrets.TG_TOKEN }}
      TG_CHAT_ID: ${{ secrets.TG_CHAT_ID }}
      KRX_ID: ${{ secrets.KRX_ID }}
      KRX_PW: ${{ secrets.KRX_PW }}
      DATA_SOURCE: ${{ github.event_name == 'workflow_dispatch' && inputs.data_source || 'auto' }}
      FORCE: ${{ github.event_name == 'workflow_dispatch' && inputs.trigger_source != 'external' && inputs.force && 'true' || 'false' }}
      AUTO_TRIGGER: ${{ github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.trigger_source == 'external') }}
      TRIGGER_SOURCE: ${{ github.event_name == 'schedule' && 'github_backup' || (inputs.trigger_source == 'external' && 'external' || 'manual') }}

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4
        with:
          ref: main
          persist-credentials: true

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'
          cache: pip

      - name: Select run mode
        shell: bash
        env:
          EVENT_NAME: ${{ github.event_name }}
          EVENT_SCHEDULE: ${{ github.event.schedule }}
          MANUAL_MODE: ${{ inputs.mode }}
        run: |
          if [ "$EVENT_NAME" = "workflow_dispatch" ]; then
            echo "MODE=${MANUAL_MODE:-probe}" >> "$GITHUB_ENV"
          elif [ "$EVENT_SCHEDULE" = '47 2 * * 1-5' ]; then
            echo 'MODE=intraday' >> "$GITHUB_ENV"
          else
            echo 'MODE=main' >> "$GITHUB_ENV"
          fi
          echo "Event=$EVENT_NAME / schedule=$EVENT_SCHEDULE"

      - name: Check schedule timing and duplicate deliveries
        id: gate
        shell: bash
        run: python stock-alarm/schedule_gate.py

      - name: Install Korean fonts
        if: steps.gate.outputs.proceed == 'true'
        run: sudo apt-get update -qq && sudo apt-get install -y -qq fonts-nanum fonts-noto-cjk

      - name: Install dependencies
        if: steps.gate.outputs.proceed == 'true'
        run: python -m pip install -r requirements.txt

      - name: Run Stock Alarm
        if: steps.gate.outputs.proceed == 'true'
        shell: bash
        run: |
          if [ -f stock-alarm/stock_alarm.py ]; then
            python stock-alarm/stock_alarm.py
          elif [ -f stock_alarm.py ]; then
            python stock_alarm.py
          else
            echo 'ERROR: stock_alarm.py 파일이 없습니다.' >&2
            exit 1
          fi

      - name: Commit history files
        if: always() && steps.gate.outputs.proceed == 'true'
        shell: bash
        run: |
          if [ -d history ]; then
            git config user.name 'github-actions[bot]'
            git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
            git add history/*.csv 2>/dev/null || true
            if ! git diff --cached --quiet; then
              git commit -m 'Update stock history [skip ci]'
              git push
            fi
          fi
