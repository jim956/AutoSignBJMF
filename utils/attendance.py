"""
签到功能模块
负责执行签到任务
"""

import logging
import os
import re

import requests
from bs4 import BeautifulSoup

from .user_info import get_user_and_class_info

logger = logging.getLogger(__name__)


def _response_preview(response, limit=500):
    """返回可放入错误日志的响应摘要，避免把整页 HTML 写入日志。"""
    if response is None:
        return "<无响应>"
    text = re.sub(r"\s+", " ", response.text or "").strip()
    return text[:limit] + ("..." if len(text) > limit else "")

# 排查站点改版时，设置环境变量 BJMF_DEBUG_HTML=1 才会把未签到的页面落盘，
# 避免正常运行时在进程工作目录里不断产生 debug_html.txt 垃圾文件。
DEBUG_HTML = os.getenv("BJMF_DEBUG_HTML", "").strip().lower() in ("1", "true", "yes")
DEBUG_HTML_PATH = os.getenv("BJMF_DEBUG_HTML_PATH", "debug_html.txt")


def Task(student):
    """
    执行签到任务
    
    Args:
        student (dict): 学生配置信息
        
    Returns:
        tuple: (用户名, 签到状态) 
               状态可能为: 'success'(成功), 'already_signed'(已签到), 'not_started'(未开始), 
                          'no_sign_in'(无签到), 'error'(错误), 'skip'(跳过)
    """
    try:
        # 先获取用户和班级信息
        user_info, class_info = get_user_and_class_info(student)
        
        # 检查是否成功获取了用户信息，如果没有则跳过该用户
        user_name = user_info.get('name', '未找到')
        if user_name == "未找到":
            logger.warning("无法获取用户信息，可能是cookie过期或无效，跳过用户 %s 的签到任务", student['name'])
            return student.get('name', '未知'), 'skip'
            
        # 班级 ID 以任务里记录的为准：
        # 一个账号可能加入了多个班级，页面抓到的「第一个班级」不一定是
        # 这条任务要签到的班级，只有任务没记录时才退回到页面上的班级。
        ClassID = (student.get('class') or '').strip()
        if not ClassID or ClassID == "未找到":
            ClassID = class_info.get('class_id', '')
        if not ClassID or ClassID == "未找到":
            logger.warning("无法确定 %s 的班级 ID，跳过签到", student.get('name', '未知'))
            return student.get('name', '未知'), 'skip'
            
        # 使用从网页获取的姓名，如果获取失败则使用配置文件中的
        name = user_info.get('name', student['name'])
        if not name or name == "未找到":
            name = student['name']
            
        # 检查是否成功获取了班级信息，如果没有也跳过该用户
        class_name = class_info.get('class_name', '未找到')
        if class_name == "未找到" and not ClassID:
            logger.warning("无法获取班级信息，跳过用户 %s 的签到任务", name)
            return name, 'skip'
            
        lat = student['lat']
        lng = student['lng']
        ACC = student['acc']
        
        # 使用 requests.Session 保持会话
        session = requests.Session()
        
        # 设置Headers
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; X64; Linux; Android 9;) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Firefox/92.0  WeChat/x86_64 Weixin NetType/4G Language/zh_CN ABI/x86_64',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/wxpic,image/tpg,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Cookie': student['cookie']}
        
        # 添加Cookie
        # 优先使用完整cookie字符串，如果格式不标准则尝试提取
        session.headers.update(headers)
        
        # 1. 访问个人中心以触发 remember_me 自动登录并获取 session cookie
        warmup_url = "https://bjmf.k8n.cn/student/my"
        try:
            session.get(warmup_url, timeout=10)
            logger.debug("会话预热 %s 成功", warmup_url)
        except Exception as e:
            logger.warning("会话预热失败 url=%s error=%s", warmup_url, e, exc_info=True)

        # 2. 探测所有签到/打卡模块的列表页，合并所有签到项
        module_list = ['punchs', 'daka']
        all_matches = []
        all_punch_types = {}  # {id: punch_type}，记录每个签到项所属的模块类型
        response = None

        for module in module_list:
            list_url = f'https://bjmf.k8n.cn/student/course/{ClassID}/{module}'
            session.headers.update({'Referer': f'https://bjmf.k8n.cn/student/course/{ClassID}'})

            try:
                response = session.get(list_url, timeout=10)
                logger.debug("获取 %s 列表页: HTTP %s url=%s", module, response.status_code, response.url)
            except Exception as e:
                logger.error("获取签到列表失败 module=%s url=%s error=%s", module, list_url, e, exc_info=True)
                continue

            # 策略1: 查找 punchcard_ID 格式（DOM属性，模块无关）
            pattern_id = re.compile(r'punchcard_(\d+)')
            for mid in pattern_id.findall(response.text):
                if mid not in all_punch_types:
                    all_matches.append(mid)
                    all_punch_types[mid] = module

            # 策略2: 查找链接格式，支持 punchs/punchw/puncha 等以及 daka
            pattern_link = re.compile(r'/student/(punch\w+|daka)/course/\d+/(\d+)')
            for ptype, mid in pattern_link.findall(response.text):
                if mid not in all_punch_types:
                    all_matches.append(mid)
                    all_punch_types[mid] = ptype

            # 策略3: 检查是否直接跳转到了签到/打卡页面
            current_url = response.url
            url_match = re.search(r'/student/(punch\w+|daka)/course/\d+/(\d+)', current_url)
            if url_match:
                ptype, mid = url_match.group(1), url_match.group(2)
                logger.debug("检测到直接跳转至 %s 页面，ID: %s", ptype, mid)
                if mid not in all_punch_types:
                    all_matches.append(mid)
                    all_punch_types[mid] = ptype

        # 去重
        all_matches = list(set(all_matches))

        if not all_matches:
            if response is None:
                # 两个列表页都没请求成功，没有任何页面可用于判断状态
                logger.error("获取签到列表失败，无法判断状态 user=%s class=%s", name, ClassID)
                return name, 'error'

            # 尝试检测是否已经签到
            soup_check = BeautifulSoup(response.text, 'html.parser')
            
            # 检查方式1: punch-success-info
            success_info = soup_check.find(class_='punch-success-info')
            if success_info and "已签到" in success_info.get_text():
                logger.debug("检测到已完成签到: %s", success_info.get_text(strip=True))
                return name, 'already_signed'

            # 检查方式2: punch-status
            status_div = soup_check.find(class_='punch-status')
            if status_div and "已签到" in status_div.get_text():
                logger.debug("检测到已完成签到: %s", status_div.get_text(strip=True))
                return name, 'already_signed'

            logger.debug("未找到在进行的签到/不在签到时间内 user=%s class=%s", name, ClassID)
            logger.debug("列表页状态码: %s URL: %s", response.status_code, response.url)
            
            # Save HTML for debugging（仅 BJMF_DEBUG_HTML=1 时）
            if DEBUG_HTML:
                try:
                    with open(DEBUG_HTML_PATH, "w", encoding="utf-8") as f:
                        f.write(response.text)
                    logger.debug("调试 HTML 已保存至 %s", DEBUG_HTML_PATH)
                except Exception as e:
                    logger.warning("Debug: 保存 HTML 失败: %s", e)
            
            # print(f"Debug: Response Text Preview: {response.text[:200]}") # Uncomment for more details
            return name, 'no_sign_in'

        # 处理每个签到/打卡项：同时可能存在多个（punchs + daka），
        # 全部尝试一遍，避免只签第一个就返回
        results = []
        for match in all_matches:
            logger.debug("处理签到项 id=%s module=%s", match, all_punch_types.get(match, 'punchs'))

            punch_type = all_punch_types.get(match, 'punchs')

            url1 = f"https://bjmf.k8n.cn/student/{punch_type}/course/{ClassID}/{match}"
            payload = {
                'id': match,
                'lat': lat,
                'lng': lng,
                'acc': ACC,
                'res': '',
                'gps_addr': ''
            }

            try:
                response = session.post(url1, data=payload, timeout=10)
                logger.debug("签到请求完成: 签到项=%s HTTP=%s", match, response.status_code)
            except Exception as e:
                logger.error("签到请求异常 id=%s url=%s error=%s", match, url1, e, exc_info=True)
                results.append('error')
                continue

            if response.status_code != 200:
                logger.error("签到请求失败 id=%s url=%s http=%s response=%s", match, url1, response.status_code, _response_preview(response))
                results.append('error')
                continue

            logger.debug("签到请求成功: 签到项=%s", match)
            soup_response = BeautifulSoup(response.text, 'html.parser')
            title_div = soup_response.find('div', id='title')

            if title_div:
                title_text = title_div.text.strip()
                if "已签到" in title_text:
                    logger.debug("签到项 %s 已签到，无需再次签到", match)
                    results.append('already_signed')
                elif "未开始" in title_text:
                    logger.debug("签到项 %s 未开始签到", match)
                    results.append('not_started')
                else:
                    logger.debug("签到项 %s 本次签到成功", match)
                    results.append('success')
            else:
                # 如果没有找到title_div，可能是签到成功但没有显示
                logger.error("签到响应无法解析 id=%s url=%s response=%s", match, url1, _response_preview(response))
                results.append('success')

        # 按优先级汇总多个签到项的结果
        for status in ('success', 'already_signed', 'error', 'not_started'):
            if status in results:
                return name, status
        return name, 'no_sign_in'
    except Exception:
        logger.exception("签到任务发生未处理异常，用户=%s，跳过该配置", student.get('name', '未知'))
        return student.get('name', '未知'), 'error'
