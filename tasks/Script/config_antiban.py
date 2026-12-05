# This Python file uses the following encoding: utf-8
# @author runhey
from datetime import timedelta
from pydantic import BaseModel, Field

from tasks.Component.config_base import Time, TimeDelta


class AntiBan(BaseModel):
    enable: bool = Field(default=False, description='antiban_enable_help')
    sleep_start: Time = Field(default=Time(hour=2, minute=0, second=0),
                              description='sleep_start_help')
    sleep_end: Time = Field(default=Time(hour=8, minute=0, second=0),
                            description='sleep_end_help')
    daily_active_limit: TimeDelta = Field(default=timedelta(hours=0),
                                          description='daily_active_limit_help')
    long_rest_duration: TimeDelta = Field(default=timedelta(hours=2),
                                          description='long_rest_duration_help')
    burst_rest_enable: bool = Field(default=True,
                                    description='连续活跃一定时长后在回合/任务安全边界自动微休')
    burst_run_minutes: str = Field(default='15,30',
                                   description='触发安全微休前的连续活跃时长区间(分钟), 格式 min,max')
    burst_rest_minutes: str = Field(default='2,5',
                                    description='安全微休时长区间(分钟), 格式 min,max')
    schedule_jitter_enable: bool = Field(default=True,
                                         description='任务调度 next_run 正向随机偏移抖动')
    schedule_jitter_minutes: str = Field(default='1,8',
                                          description='正向随机偏移区间(分钟), 格式 min,max')
